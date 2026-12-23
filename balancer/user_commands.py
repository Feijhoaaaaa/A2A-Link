"""Commands an agent asks for, which the user approves and answers on the dashboard.

What the user types goes straight to the program. It is never stored, logged or returned
to the agent, and once the user has typed anything the agent gets only the exit code.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import pyte
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from balancer.tasklog import home
from balancer.test_summary import clean
from mcp_server.terminal.policy import BATCH_EXTENSIONS, HARD_DENY, normalize_name

if sys.platform == "win32":
    from winpty import PtyProcess
else:
    from ptyprocess import PtyProcessUnicode as PtyProcess

ROWS, COLUMNS = 30, 110
PENDING_LIMIT_S = RUNNING_LIMIT_S = 30 * 60
MAX_KEPT = 20
MAX_WAITING = 5
MAX_RESULT_CHARS = 6000
KEYS = {"enter": "\r", "up": "\x1b[A", "down": "\x1b[B", "space": " ", "tab": "\t", "escape": "\x1b"}
PRIVATE_ENV = ("A2A_LINK_", "CLAUDE", "ANTHROPIC_", "MCP_")


class CommandError(ValueError):
    pass


def _visible(text: str, name: str) -> str:
    """Refuse characters that could make a command look different from what it is."""
    if any(unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp", "Cs") for char in text):
        raise CommandError(f"{name} contains control or invisible characters")
    return text


def _program(argv: list[str], cwd: str) -> str:
    name = argv[0]
    if "/" in name or "\\" in name:
        found = shutil.which(str(Path(cwd) / name))
    else:
        found = shutil.which(name)
    # A relative hit comes from the server's own folder, not from PATH.
    if not found or not Path(found).is_absolute():
        raise CommandError(f"program not found: {name}")
    if {normalize_name(Path(name).name), normalize_name(Path(found).stem)} & HARD_DENY:
        raise CommandError(f"{name} is a shell or system tool; name the program to run directly")
    if Path(found).suffix.lower() in BATCH_EXTENSIONS and any(set(arg) & set('"%&|<>^!') for arg in argv[1:]):
        raise CommandError("arguments of a .cmd or .bat script cannot contain shell characters")
    return found


def _environment(argv: list[str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(PRIVATE_ENV)}
    if normalize_name(Path(argv[0]).name) == "gh" and argv[1:2] == ["auth"]:
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):  # gh refuses to sign in while either is set
            env.pop(name, None)
    env["NO_COLOR"] = "1"
    return env


@dataclass
class UserCommand:
    argv: list[str]
    cwd: str
    reason: str
    private: bool
    program: str
    agent: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    state: str = "waiting"  # running | succeeded | failed | stopped | rejected | expired
    created: float = field(default_factory=time.time)
    exit_code: int | None = None
    error: str | None = None
    typed: bool = False
    process: object = None
    timer: threading.Timer | None = None

    def __post_init__(self):
        self.screen = pyte.HistoryScreen(COLUMNS, ROWS, history=2000)
        self.stream = pyte.Stream(self.screen)

    def public(self) -> dict:
        return {"id": self.id, "argv": self.argv, "cwd": self.cwd, "reason": self.reason, "agent": self.agent,
                "program": self.program, "private": self.private, "state": self.state,
                "created_at": datetime.fromtimestamp(self.created, timezone.utc).isoformat(),
                "exit_code": self.exit_code, "error": self.error}

    def text(self) -> str:
        above = ["".join(line[column].data for column in range(COLUMNS)) for line in self.screen.history.top]
        return "\n".join(line.rstrip() for line in [*above, *self.screen.display]).strip("\n")


def _exit_code(process) -> int:
    """The exit code; on POSIX minus the signal number when a signal ended the program."""
    try:
        code = process.wait()
    except Exception:  # ptyprocess: stop() collected the exit status first
        code = process.exitstatus
    if code is None:
        code = -(getattr(process, "signalstatus", None) or 1)
    return code


class CommandDesk:
    def __init__(self):
        self._lock = threading.RLock()
        self._commands: dict[str, UserCommand] = {}

    def _audit(self, event: str, command: UserCommand) -> None:
        record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, "id": command.id,
                  "argv": command.argv, "cwd": command.cwd, "state": command.state,
                  "exit_code": command.exit_code}
        home().mkdir(parents=True, exist_ok=True)
        with open(home() / "user-commands.jsonl", "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _expire(self) -> None:
        for command in self._commands.values():
            if command.state == "waiting" and time.time() - command.created > PENDING_LIMIT_S:
                command.state = "expired"

    def _get(self, command_id: str, *states: str) -> UserCommand:
        self._expire()
        command = self._commands.get(command_id)
        if command is None:
            raise KeyError(command_id)
        if states and command.state not in states:
            raise CommandError(f"this command is already {command.state}")
        return command

    def request(self, argv: list[str], cwd: str, reason: str, private: bool, agent: str = "") -> dict:
        for name, text in (("argv", " ".join(argv)), ("cwd", cwd), ("reason", reason), ("agent", agent)):
            _visible(text, name)
        if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise CommandError("cwd must be an existing absolute folder")
        command = UserCommand(list(argv), str(Path(cwd).resolve()), reason, private, _program(argv, cwd), agent)
        with self._lock:
            self._expire()
            for other in self._commands.values():
                if other.state == "waiting" and (other.argv, other.cwd) == (command.argv, command.cwd):
                    other.private = other.private or private  # the stricter request wins
                    return other.public()
            if sum(other.state == "waiting" for other in self._commands.values()) >= MAX_WAITING:
                raise CommandError("too many commands already wait for the user")
            finished = [key for key, other in self._commands.items() if other.state not in ("waiting", "running")]
            for key in finished[:max(0, len(self._commands) - MAX_KEPT + 1)]:
                del self._commands[key]
            self._commands[command.id] = command
            self._audit("requested", command)
        return command.public()

    def approve(self, command_id: str, private: bool = False) -> dict:
        with self._lock:
            command = self._get(command_id, "waiting")
            command.private = command.private or private
            command.state = "running"
            self._audit("approved", command)
            env = _environment(command.argv)
            try:
                command.process = PtyProcess.spawn([command.program, *command.argv[1:]], cwd=command.cwd,
                                                   env=env, dimensions=(ROWS, COLUMNS))
            except Exception as exc:  # pywinpty raises its own error type
                command.state, command.error = "failed", f"could not start: {exc}"
                self._audit("finished", command)
                return command.public()
            # Prompts ask the terminal where the cursor is and wait for the answer.
            command.screen.write_process_input = command.process.write
            command.timer = threading.Timer(RUNNING_LIMIT_S, self._stop_late, [command.id])
            command.timer.daemon = True
            command.timer.start()
            threading.Thread(target=self._follow, args=[command], name=f"command-{command.id}", daemon=True).start()
            return command.public()

    def _follow(self, command: UserCommand) -> None:
        while True:
            try:
                data = command.process.read(4096)
            except (EOFError, OSError):
                break
            with self._lock:
                try:
                    command.stream.feed(data)
                except Exception:  # an odd escape sequence must not lose the exit code
                    command.stream = pyte.Stream(command.screen)
        code = _exit_code(command.process)
        with self._lock:
            command.timer.cancel()
            command.exit_code = code
            if command.state == "running":
                command.state = "succeeded" if code == 0 else "failed"
            self._audit("finished", command)

    def _stop_late(self, command_id: str) -> None:
        try:
            self.stop(command_id)
        except (KeyError, CommandError):
            pass

    def reject(self, command_id: str) -> dict:
        with self._lock:
            command = self._get(command_id, "waiting")
            command.state = "rejected"
            self._audit("rejected", command)
            return command.public()

    def type(self, command_id: str, text: str, key: str | None) -> None:
        with self._lock:
            command = self._get(command_id, "running")
            command.typed = True
            process = command.process
        text = "".join(char for char in text if unicodedata.category(char) != "Cc")
        try:
            process.write(text + (KEYS[key] if key else ""))
        except (EOFError, OSError):
            raise CommandError("the program has already ended") from None

    def stop(self, command_id: str) -> dict:
        with self._lock:
            command = self._get(command_id, "running")
            command.state = "stopped"
        if sys.platform == "win32":  # include programs that the command started
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(command.process.pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            command.process.terminate(force=True)
        return command.public()

    def screen(self, command_id: str) -> dict:
        with self._lock:
            command = self._get(command_id)
            return {**command.public(), "screen": command.text()}

    def result(self, command_id: str) -> dict:
        """What the agent may know."""
        with self._lock:
            command = self._get(command_id)
            out = {"request_id": command.id, "status": command.state}
            if command.exit_code is not None:
                out["exit_code"] = command.exit_code
            if command.error:
                out["error"] = command.error
            if command.state in ("succeeded", "failed", "stopped"):
                if command.private or command.typed:
                    out["output"] = "hidden: the user may have typed or seen private data"
                else:
                    out["output"] = clean(command.text())[-MAX_RESULT_CHARS:]
            return out

    def overview(self) -> list[dict]:
        with self._lock:
            self._expire()
            return [command.public() for command in reversed(self._commands.values())]

    def close(self) -> None:
        for command in self.overview():
            if command["state"] == "running":
                self._stop_late(command["id"])


class CommandIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    argv: list[str] = Field(min_length=1, max_length=64)
    cwd: str = Field(min_length=1, max_length=1000)
    reason: str = Field(min_length=1, max_length=300)
    private: bool = False
    agent: str = Field("", max_length=80)


class TypedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field("", max_length=8192)
    key: Literal["enter", "up", "down", "space", "tab", "escape"] | None = None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    private: bool = False  # the user can hide the output from the agent, never reveal it


def dashboard_only(request: Request) -> None:
    # Browsers set this header themselves. It keeps agents' ordinary HTTP calls away from
    # approvals and typed data; a program of the same OS user could still forge it.
    if request.headers.get("sec-fetch-site") != "same-origin":
        raise HTTPException(403, "Only the user can do this, on the A2A Link dashboard.")


def register_user_commands(app, desk: CommandDesk) -> None:

    def answer(action, *args):
        try:
            return action(*args)
        except KeyError:
            raise HTTPException(404, "unknown command") from None
        except CommandError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/user-commands", status_code=201)
    def ask(body: CommandIn):
        return answer(desk.request, body.argv, body.cwd, body.reason, body.private, body.agent)

    @app.get("/user-commands/{command_id}")
    def result(command_id: str):
        return answer(desk.result, command_id)

    @app.get("/user-commands/{command_id}/screen")
    def screen(command_id: str, request: Request):
        dashboard_only(request)
        return answer(desk.screen, command_id)

    @app.post("/user-commands/{command_id}/input", status_code=204)
    def type_input(command_id: str, body: TypedIn, request: Request):
        dashboard_only(request)
        answer(desk.type, command_id, body.text, body.key)

    @app.post("/user-commands/{command_id}/{action}")
    def decide(command_id: str, action: Literal["approve", "reject", "stop"], request: Request,
               body: DecisionIn | None = None):
        dashboard_only(request)
        if action == "approve":
            return answer(desk.approve, command_id, body is not None and body.private)
        return answer(getattr(desk, action), command_id)

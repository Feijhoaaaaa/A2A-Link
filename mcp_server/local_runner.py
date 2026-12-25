"""On-demand test runner for this computer: starts with the first job, exits when idle."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx

from balancer.tasklog import LOCAL_REGISTRATION_FILE
from mcp_server.project_tests import PLATFORM, TestCommand, TestStore, link_home
from mcp_server.test_runner import (EXIT_OK, PASSTHROUGH_ENV, ProfileError, Runner, RunnerClient, RunnerError,
                                    RunnerSettings, TestProfile, detect_cpu_count)

log = logging.getLogger("a2a_link.local_runner")
PROJECT = Path(__file__).resolve().parents[1]
IDLE_EXIT_S = 120
UNREACHABLE_EXIT_S = 300
START_GRACE_S = 15  # a new process needs a moment before it holds the lock


def runner_dir() -> Path:
    path = link_home() / "runner-local"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _only_one():
    """Yield whether this process now holds the runner lock; the OS frees it on exit."""
    with open(runner_dir() / "lock", "a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def runner_active() -> bool:
    with _only_one() as free:
        return not free


def runner_problem() -> str | None:
    """Why a queued job is not starting, from the last runner's log."""
    if runner_active():
        return None
    try:
        lines = (runner_dir() / "runner.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        lines = []
    return "The local runner is not running. " + " | ".join(lines[-3:])


def _python() -> str:
    """The server runs as "A2A Link.exe". A runner started with it inherits the caller's job object
    and may then not start the process that guards the tests, so use the environment's Python."""
    python = Path(sys.prefix) / "Scripts" / "python.exe"
    return str(python) if os.name == "nt" and python.is_file() else sys.executable


def ensure_local_runner(base_url: str) -> None:
    """Start the runner unless it is running. A lost race is harmless: the second one exits."""
    starting = runner_dir() / "starting"
    try:
        # File times can be slightly ahead of time.time() on Windows.
        recent = abs(time.time() - starting.stat().st_mtime) < START_GRACE_S
    except FileNotFoundError:
        recent = False
    if recent or runner_active():
        return
    starting.touch()
    env = {**os.environ, "PYTHONPATH": str(PROJECT)}
    options = {"cwd": PROJECT, "env": env, "stdin": subprocess.DEVNULL}
    argv = [_python(), "-P", "-m", "mcp_server.local_runner", base_url]
    with open(runner_dir() / "runner.log", "wb") as output:
        options.update(stdout=output, stderr=output)
        if os.name != "nt":
            subprocess.Popen(argv, start_new_session=True, **options)
            return
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:  # leave the chat's job object, so tests outlive the chat that started them
            subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except OSError:
            subprocess.Popen(argv, creationflags=flags, **options)


_PYTEST = re.compile(r"""(?:"([^"]*python[\d.]*(?:\.exe)?)"|([^\s"&|;]*python[\d.]*(?:\.exe)?))"?\s+-m\s+pytest\b""", re.I)
_OWN_CHOICE = re.compile(r"(?:^|\s)(?:-n(?:[\s=\d]|auto|logical)|--numprocesses|--dist|--pdb|(?:-p\s*)?no:xdist)")


def _interpreter(argv: list[str]) -> list[str] | None:
    """The start of the command that runs Python for pytest, also inside a shell line or WSL."""
    for i in range(1, len(argv) - 1):
        if argv[i:i + 2] == ["-m", "pytest"]:
            return argv[:i]
    program = Path(argv[0])
    if program.stem.lower() in ("pytest", "py.test"):
        return [str(program.with_name("python.exe" if os.name == "nt" else "python"))]
    found = _PYTEST.search(" ".join(argv))
    return [found[1] or found[2]] if found else None


def _has_xdist(interpreter: list[str]) -> bool:
    env = {k: v for k, v in os.environ.items() if k.upper() in PASSTHROUGH_ENV}
    try:
        return subprocess.run([*interpreter, "-c", "import xdist"], cwd=runner_dir(), env=env, timeout=30,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def choose_workers(command: TestCommand, cpu_count: int) -> int | None:
    """How many pytest processes to use; None leaves the command as it is.

    Half of the logical CPUs by default: the computer stays usable and tests with time limits
    are not starved. A command that sets its own number, or has no pytest-xdist, is not changed.
    """
    argv = list(command.argv)
    workers = command.workers or max(1, cpu_count // 2)
    if workers == 1 or _OWN_CHOICE.search(" ".join(argv)):
        return None
    interpreter = _interpreter(argv)
    if interpreter is None:  # e.g. a script that starts pytest: only when asked for
        return command.workers
    return workers if _has_xdist(interpreter) else None


class ApprovedTests:
    """Resolve job profiles against the commands the user approved, read fresh for each job."""

    def resolve(self, name) -> TestProfile:
        command = TestStore().find(name) if isinstance(name, str) else None
        if command is None:
            raise ProfileError(f"test {name!r} is not approved on this computer")
        profile = TestProfile.parse({"argv": list(command.argv), "cwd": command.directory or None,
                                     "timeout_s": command.timeout_s})
        return replace(profile, pytest_workers=choose_workers(command, detect_cpu_count()))


def _registration_secret() -> str:
    path = link_home() / LOCAL_REGISTRATION_FILE
    try:
        if secret := path.read_text(encoding="utf-8").strip():
            return secret
    except FileNotFoundError:
        pass
    # Written completely before it gets its name, so a crash cannot leave an empty secret.
    draft = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    with open(os.open(draft, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
        stream.write(secrets.token_urlsafe(32))
    os.replace(draft, path)
    return path.read_text(encoding="utf-8").strip()


class _Stop(Exception):
    pass


def serve(base_url: str, *, http: httpx.Client | None = None, idle_exit_s: float = IDLE_EXIT_S,
          settings: RunnerSettings | None = None) -> int:
    state_file = runner_dir() / "state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        state = {"generation": 0, "busy": False}

    def save(**changes) -> None:
        state.update(changes)
        state_file.write_text(json.dumps(state), encoding="utf-8")

    if state["busy"]:
        # The previous runner died during a job. Its slot stays held on the balancer because
        # nothing proved the tests stopped, so continue under a new ID.
        save(generation=state["generation"] + 1, busy=False)
    runner_id = f"local-{PLATFORM}" + (f"-{state['generation'] + 1}" if state["generation"] else "")
    client = http or httpx.Client(timeout=20)
    response = client.post(base_url.rstrip("/") + "/runners/register",
                           headers={"Authorization": f"Bearer {_registration_secret()}"},
                           json={"runner_id": runner_id, "platform": PLATFORM,
                                 "labels": [PLATFORM, "local"], "rotate": True})
    if response.is_error:
        log.error("registration refused (HTTP %s). Restart the A2A Link server to load this version.",
                  response.status_code)
        return 1
    api = RunnerClient(base_url, runner_id, response.json()["token"], http)
    claim, last_ok, last_job = api.claim, time.monotonic(), time.monotonic()

    def tracked_claim():
        nonlocal last_ok, last_job
        try:
            job = claim()
        except RunnerError:
            if time.monotonic() - last_ok > UNREACHABLE_EXIT_S:
                raise _Stop from None
            raise
        last_ok = time.monotonic()
        if job is not None:
            save(busy=True)
            last_job = last_ok
        elif last_ok - last_job > idle_exit_s:
            raise _Stop
        return job

    api.claim = tracked_claim
    runner = Runner(api, runner_dir() / "jobs", profile_catalog=ApprovedTests(),
                    settings=settings or RunnerSettings(idle_poll_s=1.0))
    log.info("%s is ready", runner_id)
    try:
        while (code := runner.run(max_jobs=1)) == EXIT_OK:
            save(busy=False)
            last_job = time.monotonic()
        return code
    except _Stop:
        return EXIT_OK
    finally:
        api.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for _ in range(15):  # runner_active() may hold the lock for a moment
        with _only_one() as free:
            if free:
                (runner_dir() / "starting").unlink(missing_ok=True)
                try:
                    return serve(sys.argv[1])
                except httpx.HTTPError as exc:
                    log.error("cannot reach the balancer: %s", exc)
                    return 1
        time.sleep(0.2)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

"""Named test commands per project: approved once by the user, run by the local runner."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import httpx

from balancer.test_summary import summarize
from mcp_server.test_snapshot import create_snapshot

PLATFORM = "windows" if os.name == "nt" else "linux"
LOCAL_TARGET = {"labels": [PLATFORM, "local"]}
DEFAULT_TIMEOUT_S = 3600
LOCK_WAIT_S = 10
RETRY_S = 5
MAX_PROBLEMS = 6  # in a row, before waiting is pointless
FINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "lost", "partial"})
MAX_WORKERS = 64
MAX_EARLIER = 200  # replaced commands, kept for queued jobs and the request history
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")


class TestCommandError(ValueError):
    __test__ = False


def link_home() -> Path:
    return Path(os.environ.get("A2A_LINK_HOME") or Path.home() / ".a2a_link")


# --- projects ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Project:
    root: Path   # this checkout or worktree
    main: Path   # the main checkout, which holds virtual environments
    key: str     # shared by every worktree of the repository

    @property
    def name(self) -> str:
        return self.main.name


def find_project(cwd: str) -> Project:
    if not isinstance(cwd, str) or not Path(cwd).is_dir():
        raise TestCommandError(f"cwd is not an existing directory: {cwd}")

    def git(*args: str) -> str:
        done = subprocess.run(["git", "rev-parse", *args], cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL, timeout=30)
        if done.returncode:
            raise TestCommandError("the project must be a Git repository")
        return done.stdout.strip()

    root = Path(git("--show-toplevel")).resolve()
    common = Path(git("--path-format=absolute", "--git-common-dir")).resolve()
    return Project(root, common.parent if common.name == ".git" else root, os.path.normcase(common))


# --- approved commands ---------------------------------------------------------------------

@dataclass(frozen=True)
class TestCommand:
    __test__ = False

    argv: tuple[str, ...]
    directory: str = ""
    timeout_s: int = DEFAULT_TIMEOUT_S
    workers: int | None = None  # pytest processes; None: chosen by the runner

    def record(self) -> dict:
        # "workers" only when set, so IDs of commands approved before it existed stay valid.
        return {"command": list(self.argv), "directory": self.directory, "timeout_s": self.timeout_s,
                **({"workers": self.workers} if self.workers else {})}

    def same_command(self, other: "TestCommand | None") -> bool:
        """Equal in everything the user approves. The process count only changes the speed."""
        return other is not None and replace(self, workers=None) == replace(other, workers=None)

    @classmethod
    def load(cls, raw: dict) -> "TestCommand":
        return cls(tuple(raw["command"]), raw["directory"], raw["timeout_s"], raw.get("workers"))


def check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise TestCommandError("name must be 1-40 letters, digits, spaces or . _ -")
    return name


def make_command(project: Project, argv: list[str], directory: str = "",
                 timeout_s: int = DEFAULT_TIMEOUT_S) -> TestCommand:
    """Validate a proposed command and pin its program to an absolute path."""
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a and "\0" not in a for a in argv)):
        raise TestCommandError('command must be a list, e.g. ["C:/app/.venv/Scripts/python.exe", "-m", "pytest", "-q"]')
    if type(timeout_s) is not int or not 1 <= timeout_s <= 86400:
        raise TestCommandError("timeout_s must be between 1 and 86400")
    folder = (project.root / (directory or "")).resolve()
    if not folder.is_dir() or not folder.is_relative_to(project.root):
        raise TestCommandError(f"directory is not a folder inside the project: {directory}")
    relative = folder.relative_to(project.root).as_posix()
    program = Path(argv[0])
    if program.is_absolute():
        found = shutil.which(argv[0])
    elif len(program.parts) > 1:
        # Snapshots leave out virtual environments, so use the one installed in the project.
        bases = (folder, project.main / relative, project.root, project.main)
        found = next((hit for base in bases if (hit := shutil.which(str(base / program)))), None)
    else:
        found = shutil.which(argv[0])
    if not found:
        raise TestCommandError(f"program not found: {argv[0]}")
    return TestCommand((os.path.abspath(found), *argv[1:]), "" if relative == "." else relative, timeout_s)


def set_workers(command: TestCommand, workers: int) -> TestCommand:
    """0 lets the runner choose, 1 runs in one process."""
    if type(workers) is not int or not 0 <= workers <= MAX_WORKERS:
        raise TestCommandError(f"workers must be between 0 and {MAX_WORKERS}")
    return replace(command, workers=workers or None)


_SHELLS = frozenset({"cmd", "powershell", "pwsh"})
_WSL = re.compile(r"""(?:^|[\s"'&(;\\/])wsl(?:\.exe)?["']?(?=\s|$)""", re.I)
_DISTRO = re.compile(r"""\s(?:-d|--distribution)[\s=]+["']?([\w.-]+)""")


def runs_on(command: TestCommand) -> str:
    """Where the tests really run: "Windows", "WSL · Ubuntu" or "Linux"."""
    text, program = " ".join(command.argv), Path(command.argv[0]).stem.lower()
    if PLATFORM == "windows":
        if program != "wsl" and not (program in _SHELLS and _WSL.search(text)):
            return "Windows"
        distro = _DISTRO.search(text)
        return f"WSL · {distro[1]}" if distro else "WSL"
    distro = os.environ.get("WSL_DISTRO_NAME")
    return f"WSL · {distro}" if distro else "Linux"


def profile_id(project_key: str, project_name: str, name: str, command: TestCommand) -> str:
    """Names one exact approved command; any change produces another ID."""
    digest = hashlib.sha256(json.dumps([project_key, name, command.record()]).encode()).hexdigest()[:12]
    return f"{_slug(f'{project_name}-{name}')}-{digest}"


def _project_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _slug(text: str) -> str:
    return (re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-") or "project")[:80]


class TestStore:
    """``project-tests.json``: approved commands, plus proposals waiting for the user."""

    __test__ = False

    def __init__(self, home: Path | None = None):
        self.path = (home or link_home()) / "project-tests.json"

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except ValueError as exc:
            raise TestCommandError(f"{self.path} is not valid JSON: {exc}") from None
        return {"projects": data.get("projects", {}), "pending": data.get("pending", {})}

    @contextmanager
    def _locked(self):
        """One change at a time across processes; the OS frees the lock when a process ends."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(f".{self.path.name}.lock"), "a+b") as stream:
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TestCommandError(f"{self.path} is in use; try again") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    def _write(self, data: dict) -> None:
        draft = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}")
        draft.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        for attempt in range(50):
            try:
                os.replace(draft, self.path)
                return
            except PermissionError:  # Windows refuses while another process reads the file
                if attempt == 49:
                    draft.unlink(missing_ok=True)
                    raise
                time.sleep(0.02)

    def tests(self, project: Project) -> dict[str, TestCommand]:
        entry = self._read()["projects"].get(project.key, {})
        return {name: TestCommand.load(raw) for name, raw in entry.get("tests", {}).items()}

    def propose(self, project: Project, name: str, command: TestCommand) -> str:
        proposal = profile_id(project.key, project.name, name, command)
        with self._locked():
            data = self._read()
            data["pending"][proposal] = {"key": project.key, "project": project.name, "name": name,
                                         **command.record()}
            self._write(data)
        return proposal

    def pending(self) -> dict[str, dict]:
        return self._read()["pending"]

    def approve(self, proposal: str) -> None:
        with self._locked():
            data = self._read()
            raw = data["pending"].pop(proposal, None)
            if raw is None:
                raise TestCommandError(f"no pending test {proposal!r}")
            self._put(data, raw["key"], raw["project"], raw["name"], TestCommand.load(raw))
            self._write(data)

    @staticmethod
    def _put(data: dict, key: str, project_name: str, name: str, command: TestCommand) -> None:
        entry = data["projects"].setdefault(key, {"name": project_name, "tests": {}})
        if name in entry["tests"]:
            old = TestCommand.load(entry["tests"][name])
            earlier = entry.setdefault("earlier", {})
            earlier[profile_id(key, entry["name"], name, old)] = {"name": name, **old.record()}
            for stale in list(earlier)[:-MAX_EARLIER]:
                del earlier[stale]
        entry["tests"][name] = {**command.record(), "approved_at": datetime.now(timezone.utc).isoformat()}

    def allows(self, project: Project, name: str, command: TestCommand) -> bool:
        """Whether the user already agreed to this command, by itself or for the whole project."""
        entry = self._read()["projects"].get(project.key, {})
        raw = entry.get("tests", {}).get(name)
        return entry.get("trusted") is True or command.same_command(TestCommand.load(raw) if raw else None)

    def save_allowed(self, project: Project, name: str, command: TestCommand) -> bool:
        """Store a command that needs no question; False if the user has to be asked after all."""
        with self._locked():
            if not self.allows(project, name, command):
                return False
            data = self._read()
            self._put(data, project.key, project.name, name, command)
            data["pending"] = {k: raw for k, raw in data["pending"].items()
                               if (raw["key"], raw["name"]) != (project.key, name)}
            self._write(data)
            return True

    def projects(self) -> list[dict]:
        return [{"id": _project_id(key), "name": entry["name"], "tests": len(entry["tests"]),
                 "trusted": entry.get("trusted") is True} for key, entry in self._read()["projects"].items()]

    def _trust(self, data: dict, key: str) -> None:
        data["projects"][key]["trusted"] = True
        for proposal, raw in list(data["pending"].items()):
            if raw["key"] == key:
                self._put(data, key, raw["project"], raw["name"], TestCommand.load(raw))
                del data["pending"][proposal]

    def trust_project_of(self, proposal: str) -> None:
        """Approve this test and every later one of its project."""
        with self._locked():
            data = self._read()
            raw = data["pending"].get(proposal)
            if raw is None:
                raise TestCommandError(f"no pending test {proposal!r}")
            data["projects"].setdefault(raw["key"], {"name": raw["project"], "tests": {}})
            self._trust(data, raw["key"])
            self._write(data)

    def set_trusted(self, project_id: str, trusted: bool) -> None:
        with self._locked():
            data = self._read()
            key = next((k for k in data["projects"] if _project_id(k) == project_id), None)
            if key is None:
                raise TestCommandError(f"no project {project_id!r}")
            if trusted:
                self._trust(data, key)
            else:
                data["projects"][key]["trusted"] = False
            self._write(data)

    def reject(self, proposal: str) -> None:
        with self._locked():
            data = self._read()
            if data["pending"].pop(proposal, None) is not None:
                self._write(data)

    def names(self, profiles: list) -> list[dict | None]:
        """Project and test behind each profile ID, also after the approved command changed."""
        known, places = {}, {}
        for key, entry in self._read()["projects"].items():
            for old, raw in entry.get("earlier", {}).items():
                places[old] = runs_on(TestCommand.load(raw))
            for name, raw in entry["tests"].items():
                known[_slug(f"{entry['name']}-{name}")] = {"project": entry["name"], "name": name}
                command = TestCommand.load(raw)
                places[profile_id(key, entry["name"], name, command)] = runs_on(command)
        out = []
        for profile in profiles:
            stem = re.sub(r"-[0-9a-f]{12}$", "", profile) if isinstance(profile, str) else None
            out.append({**known.get(stem, {"project": None, "name": stem}), "runs_on": places.get(profile)}
                       if stem else None)
        return out

    def find(self, profile: str) -> TestCommand | None:
        for key, entry in self._read()["projects"].items():
            for name, raw in entry["tests"].items():
                command = TestCommand.load(raw)
                if profile_id(key, entry["name"], name, command) == profile:
                    return command
            # A queued job keeps its command when another agent replaces it, if that is still allowed.
            if raw := entry.get("earlier", {}).get(profile):
                command, current = TestCommand.load(raw), entry["tests"].get(raw["name"])
                if entry.get("trusted") is True or (current and command.same_command(TestCommand.load(current))):
                    return command
        return None


# --- requests ------------------------------------------------------------------------------

def submit(service, project: Project, name: str, command: TestCommand, *, session_ref=None) -> dict:
    """Snapshot the checkout and queue the approved command for the local runner."""
    from mcp_server.local_runner import ensure_local_runner
    artifact = create_snapshot(project.root, {}, link_home() / "participant-snapshots")
    try:
        service.upload_test_snapshot(artifact.archive_path, artifact.sha256)
    finally:
        artifact.archive_path.unlink(missing_ok=True)
    request_id = str(uuid.uuid4())
    service.create_test_request(
        request_id=request_id, snapshot_sha256=artifact.sha256, targets=[LOCAL_TARGET],
        profile=profile_id(project.key, project.name, name, command), session_ref=session_ref)
    ensure_local_runner(service.base_url)
    return {"status": "queued", "request_id": request_id, "project": project.name, "test": name,
            "runs_on": runs_on(command)}


def describe(view: dict) -> dict:
    """The short form of one request: counts and failures only."""
    jobs = []
    for job in view["jobs"]:
        target = job["target"]
        row = {"target": "+".join(target["labels"]) if isinstance(target, dict) else target,
               "status": job["state"]}
        result = job.get("result") or {}
        if job["state"] in ("succeeded", "failed"):
            row.update(summarize(result.get("stdout_tail") or "", result.get("stderr_tail") or "",
                                 succeeded=job["state"] == "succeeded", error=result.get("error")))
            row.update({k: result[k] for k in ("exit_code", "duration_s") if result.get(k) is not None})
            if workers := pytest_workers(result):
                row["workers"] = workers
            if result.get("timed_out"):
                row["timed_out"] = True
        elif job["state"] == "lost":
            row["failures"] = "the runner stopped before reporting a result; start the tests again"
        elif result.get("error"):
            row["failures"] = result["error"]
        jobs.append(row)
    out = {"status": view["state"], "request_id": view["request_id"]}
    if len(jobs) == 1:
        jobs[0].pop("target")
        return {**jobs[0], **out}
    return {**out, "jobs": jobs}


def pytest_workers(result: dict | None) -> int | None:
    args = ((result or {}).get("resources") or {}).get("parallel_args_applied") or []
    return int(args[1]) if len(args) == 2 and args[0] == "-n" and args[1].isdigit() else None


def is_local(view: dict) -> bool:
    return any(job["target"] == LOCAL_TARGET for job in view["jobs"])


def fetch_result(service, request_id: str, wait_s: float = 0, log_lines: int = 0, *,
                 load=None, sleep=time.sleep) -> dict:
    from mcp_server.local_runner import ensure_local_runner, runner_problem
    load = load or service.get_test_request
    deadline = time.monotonic() + max(0.0, min(float(wait_s), 55.0))
    view = load(request_id)
    if view["state"] == "queued" and is_local(view):
        ensure_local_runner(service.base_url)
    while view["state"] not in FINAL_STATES and time.monotonic() < deadline:
        sleep(1)
        view = load(request_id)
    out = describe(view)
    if view["state"] == "queued" and is_local(view) and (problem := runner_problem()):
        out["hint"] = problem
    if log_lines > 0:
        out["log"] = {job["job_id"]: log_tail(service, request_id, job, min(int(log_lines), 400))
                      for job in view["jobs"]}
    return out


def wait_for_result(service, request_id: str) -> dict:
    """Block until the tests end. Short outages pass; a missing runner or balancer does not."""
    from mcp_server.issue_service import IssueAPIError
    problems = 0
    while True:
        try:
            out = fetch_result(service, request_id, 55)
            if out["status"] in FINAL_STATES:
                return out
            problems = problems + 1 if "hint" in out else 0
        except IssueAPIError as exc:
            if exc.status_code < 500:
                return {"status": "error", "request_id": request_id, "error": str(exc)}
            problems, out = problems + 1, {"error": str(exc)}
        except httpx.HTTPError as exc:
            problems, out = problems + 1, {"error": f"{type(exc).__name__}: {exc}"}
        if problems >= MAX_PROBLEMS:
            return {"request_id": request_id, **out, "status": "error"}
        if problems:
            time.sleep(RETRY_S)


def log_tail(service, request_id: str, job: dict, lines: int) -> str:
    size = 64 * 1024
    page = service.test_log(request_id, job["job_id"], max(0, job["log_stored_bytes"] - size), size)
    return "\n".join(page["text"].splitlines()[-lines:])

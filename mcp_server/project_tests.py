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

from balancer.test_summary import failed_tests, summarize
from mcp_server.test_snapshot import SnapshotError, check_includes, create_snapshot

PLATFORM = "windows" if os.name == "nt" else "linux"
LOCAL_TARGET = {"labels": [PLATFORM, "local"]}
PARALLEL_TARGET = {"labels": [PLATFORM, "local-parallel"]}
ONLY_FAILED = "@failed-"  # in a job's profile, followed by the ID of a saved list of tests
DEFAULT_TIMEOUT_S = 3600
LOCK_WAIT_S = 10
RETRY_S = 5
MAX_PROBLEMS = 6  # in a row, before waiting is pointless
FINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "lost", "partial"})
MAX_WORKERS = 64
FAILED_SUFFIX = " · failed only"
MAX_OUTCOMES = 100
START_LIMIT_S = 120  # between the approval and the request on the balancer
WAITING_POLL_S = 3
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
    include: tuple[str, ...] = ()  # paths that Git ignores but the copy needs, from the project root

    def record(self) -> dict:
        # The later fields only when set, so IDs of commands approved before it existed stay valid.
        return {"command": list(self.argv), "directory": self.directory, "timeout_s": self.timeout_s,
                **({"workers": self.workers} if self.workers else {}),
                **({"include": list(self.include)} if self.include else {})}

    def same_command(self, other: "TestCommand | None") -> bool:
        """Equal in everything the user approves. The process count only changes the speed."""
        return other is not None and replace(self, workers=None) == replace(other, workers=None)

    @classmethod
    def load(cls, raw: dict) -> "TestCommand":
        return cls(tuple(raw["command"]), raw["directory"], raw["timeout_s"], raw.get("workers"),
                   tuple(raw.get("include", ())))


def check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise TestCommandError("name must be 1-40 letters, digits, spaces or . _ -")
    return name


def make_command(project: Project, argv: list[str], directory: str = "",
                 timeout_s: int = DEFAULT_TIMEOUT_S, include: list[str] | None = None) -> TestCommand:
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
    return TestCommand((os.path.abspath(found), *argv[1:]), "" if relative == "." else relative, timeout_s,
                       include=_check_include(project, include or []))


def _check_include(project: Project, include: list[str]) -> tuple[str, ...]:
    if not isinstance(include, list) or len(include) > 50 or not all(isinstance(p, str) for p in include):
        raise TestCommandError("include must be a list of at most 50 paths")
    paths = sorted({p.replace("\\", "/").removeprefix("./").rstrip("/") for p in include})
    try:
        check_includes(paths)
    except SnapshotError as exc:
        raise TestCommandError(str(exc)) from None
    _need_includes(project, paths)
    return tuple(paths)


def _need_includes(project: Project, paths) -> None:
    if missing := [p for p in paths if not (project.root / p).exists()]:
        raise TestCommandError(f"include not found in {project.root}: {', '.join(missing)}")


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
        return {"projects": data.get("projects", {}), "pending": data.get("pending", {}),
                "outcomes": data.get("outcomes", {})}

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
            runs = data["pending"].get(proposal, {}).get("runs", {})
            data["pending"][proposal] = {"key": project.key, "project": project.name, "name": name,
                                         **command.record(), **({"runs": runs} if runs else {})}
            self._write(data)
        return proposal

    def start_when_approved(self, proposal: str, snapshot_sha256: str, url: str,
                            parallel: bool = False) -> str | None:
        """Tie a copy of the code to a proposal. Returns the ID its test request will have."""
        with self._locked():
            data = self._read()
            raw = data["pending"].get(proposal)
            if raw is None:  # decided a moment ago
                return None
            runs = raw.setdefault("runs", {})
            for request_id, run in runs.items():
                if (run["snapshot"], run["url"], run.get("parallel", False)) == (snapshot_sha256, url, parallel):
                    return request_id
            request_id = str(uuid.uuid4())
            runs[request_id] = {"snapshot": snapshot_sha256, "url": url, **({"parallel": True} if parallel else {})}
            self._write(data)
            return request_id

    def withdraw(self, request_id: str) -> bool:
        """Drop a run that still waits for approval, and the question itself if nothing else needs it."""
        with self._locked():
            data = self._read()
            for proposal, raw in data["pending"].items():
                if raw.get("runs", {}).pop(request_id, None) is None:
                    continue
                if not raw["runs"]:
                    del data["pending"][proposal]
                self._settle(data, request_id, status="cancelled")
                self._write(data)
                return True
        return False

    def waiting(self, request_id: str) -> dict | None:
        """The state of a request that the balancer does not know yet."""
        data = self._read()
        for proposal, raw in data["pending"].items():
            if request_id in raw.get("runs", {}):
                return {"status": "needs_approval", "approval_id": proposal, "test": raw["name"]}
        outcome = data["outcomes"].get(request_id)
        if outcome is None:
            return None
        if outcome["status"] == "queued" and time.time() - outcome["at"] > START_LIMIT_S:
            return {"status": "error", "error": "the approved test did not start; call start_tests again"}
        return {k: v for k, v in outcome.items() if k != "at"}

    @staticmethod
    def _settle(data: dict, request_id: str, **outcome) -> None:
        data["outcomes"].pop(request_id, None)
        data["outcomes"][request_id] = {**outcome, "at": time.time()}
        for old in list(data["outcomes"])[:-MAX_OUTCOMES]:
            del data["outcomes"][old]

    def settle(self, request_id: str, **outcome) -> None:
        with self._locked():
            data = self._read()
            self._settle(data, request_id, **outcome)
            self._write(data)

    def _accept(self, data: dict, proposal: str) -> list[dict]:
        """Move a proposal to the approved commands; returns the runs that waited for it."""
        raw = data["pending"].pop(proposal)
        command = TestCommand.load(raw)
        self._put(data, raw["key"], raw["project"], raw["name"], command)
        profile = profile_id(raw["key"], data["projects"][raw["key"]]["name"], raw["name"], command)
        runs = [{"request_id": request_id, "profile": profile, **run}
                for request_id, run in raw.get("runs", {}).items()]
        for run in runs:
            self._settle(data, run["request_id"], status="queued")
        return runs

    def pending(self) -> dict[str, dict]:
        return self._read()["pending"]

    def approve(self, proposal: str) -> list[dict]:
        """Returns the waiting runs; pass them to ``start_runs``."""
        with self._locked():
            data = self._read()
            if proposal not in data["pending"]:
                raise TestCommandError(f"no pending test {proposal!r}")
            runs = self._accept(data, proposal)
            self._write(data)
            return runs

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
            self._write(data)
            return True

    def projects(self) -> list[dict]:
        return [{"id": _project_id(key), "name": entry["name"], "tests": len(entry["tests"]),
                 "trusted": entry.get("trusted") is True} for key, entry in self._read()["projects"].items()]

    def _trust(self, data: dict, key: str) -> list[dict]:
        data["projects"][key]["trusted"] = True
        waiting = [proposal for proposal, raw in data["pending"].items() if raw["key"] == key]
        return [run for proposal in waiting for run in self._accept(data, proposal)]

    def trust_project_of(self, proposal: str) -> list[dict]:
        """Approve this test and every later one of its project."""
        with self._locked():
            data = self._read()
            raw = data["pending"].get(proposal)
            if raw is None:
                raise TestCommandError(f"no pending test {proposal!r}")
            data["projects"].setdefault(raw["key"], {"name": raw["project"], "tests": {}})
            runs = self._trust(data, raw["key"])
            self._write(data)
            return runs

    def set_trusted(self, project_id: str, trusted: bool) -> list[dict]:
        with self._locked():
            data = self._read()
            key = next((k for k in data["projects"] if _project_id(k) == project_id), None)
            if key is None:
                raise TestCommandError(f"no project {project_id!r}")
            runs = self._trust(data, key) if trusted else []
            data["projects"][key]["trusted"] = trusted
            self._write(data)
            return runs

    def reject(self, proposal: str) -> None:
        with self._locked():
            data = self._read()
            raw = data["pending"].pop(proposal, None)
            if raw is not None:
                for request_id in raw.get("runs", {}):
                    self._settle(data, request_id, status="rejected", error="the user did not approve this test")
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
            profile, only_failed, _ = profile.partition(ONLY_FAILED) if isinstance(profile, str) else (None, "", "")
            stem = re.sub(r"-[0-9a-f]{12}$", "", profile) if isinstance(profile, str) else None
            row = {**known.get(stem, {"project": None, "name": stem}), "runs_on": places.get(profile)}
            if only_failed:
                row["name"] += FAILED_SUFFIX
            out.append(row if stem else None)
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

def _upload_copy(service, project: Project, command: TestCommand) -> str:
    _need_includes(project, command.include)
    artifact = create_snapshot(project.root, {"snapshot": {"include": list(command.include)}},
                               link_home() / "participant-snapshots")
    try:
        service.upload_test_snapshot(artifact.archive_path, artifact.sha256)
    finally:
        artifact.archive_path.unlink(missing_ok=True)
    return artifact.sha256


def run_after_approval(service, project: Project, proposal: str, command: TestCommand, *,
                       parallel: bool = False) -> str | None:
    """Keep a copy of the current code, so the test starts by itself once the user approves it."""
    return TestStore().start_when_approved(proposal, _upload_copy(service, project, command), service.base_url, parallel)


def _start_runners(url: str, target: dict) -> None:
    from mcp_server.local_runner import ensure_local_runner, parallel_lanes
    for lane in range(1, parallel_lanes() + 1) if target == PARALLEL_TARGET else (0,):
        ensure_local_runner(url, lane)


def _failed_dir() -> Path:
    return link_home() / "failed-tests"


def save_failed(tests: list[str]) -> str:
    folder = _failed_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.json"):
        if time.time() - old.stat().st_mtime > 7 * 86400:
            old.unlink(missing_ok=True)
    list_id = uuid.uuid4().hex[:12]
    (folder / f"{list_id}.json").write_text(json.dumps(tests), encoding="utf-8")
    return list_id


def load_failed(list_id: str) -> tuple[str, ...]:
    if not re.fullmatch(r"[0-9a-f]{12}", list_id):
        raise TestCommandError("unknown list of failed tests")
    try:
        return tuple(json.loads((_failed_dir() / f"{list_id}.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise TestCommandError("the list of failed tests is gone; start the whole test") from None


def failed_before(service, request_id: str, project: Project, name: str, command: TestCommand) -> list[str]:
    """The tests that failed in an earlier run of the same approved test."""
    from mcp_server.local_runner import rerun_arguments
    rerun_arguments(command)
    view = service.get_test_request(request_id)
    earlier = TestStore().names([view["profile"]])[0] or {}
    if (earlier["project"], earlier["name"].removesuffix(FAILED_SUFFIX)) != (project.name, name):
        raise TestCommandError(f"{request_id} is not a run of {name!r} in {project.name}")
    if view["state"] != "failed":
        raise TestCommandError(f"that run is {view['state']}; only a failed run has tests to repeat")
    job, text, offset = view["jobs"][0], "", 0
    while offset < job["log_stored_bytes"]:
        page = service.test_log(request_id, job["job_id"], offset, 256 * 1024)
        if page["next_offset"] <= offset:
            break
        text, offset = text + page["text"], page["next_offset"]
    tests, counted = failed_tests(text)
    if not tests or len(tests) < counted and len(re.findall(r"^\s*(?:FAILED|ERROR) ", text, re.M)) < counted:
        raise TestCommandError(f"the log names {len(tests)} of {counted} failed tests; start the whole test")
    return tests


def _node_ids(tests: list[str], directory: str) -> list[str]:
    """pytest prints paths from the folder it started in, but stores them from its root folder.

    The root is any folder above the test, so every possible beginning is listed.
    """
    out = {}
    for test in tests:
        path, rest = re.match(r"(.+?\.py)(.*)", test, re.S).groups()
        parts = os.path.normpath(os.path.join(directory, path)).replace("\\", "/").split("/")
        out.update(dict.fromkeys("/".join(parts[i:]) + rest for i in range(len(parts))))
    return list(out)


def cancel(service, request_id: str) -> dict:
    store = TestStore()
    if not store.withdraw(request_id):
        if (store.waiting(request_id) or {}).get("status") != "queued" or _known(service, request_id):
            service.cancel_test_request(request_id)
        else:
            return {"status": "error", "request_id": request_id,
                    "error": "the test is just starting; try again in a few seconds"}
    return fetch_result(service, request_id, 15)


def _known(service, request_id: str) -> bool:
    return _view_or_waiting(service.get_test_request, request_id)[0] is not None


def start_runs(runs: list[dict]) -> None:
    """Queue the runs that waited for an approval. A failure is what the agent then reads."""
    from mcp_server.issue_service import IssueService
    for run in runs:
        target = PARALLEL_TARGET if run.get("parallel") else LOCAL_TARGET
        try:
            IssueService(run["url"]).create_test_request(
                request_id=run["request_id"], snapshot_sha256=run["snapshot"], targets=[target],
                profile=run["profile"], session_ref=None)
        except Exception as exc:  # the approval itself is already saved
            TestStore().settle(run["request_id"], status="error",
                               error=f"approved, but the test could not start: {type(exc).__name__}: {exc}")
            continue
        try:
            _start_runners(run["url"], target)
        except OSError:
            pass  # fetch_result starts it again


def submit(service, project: Project, name: str, command: TestCommand, *, session_ref=None,
           parallel: bool = False, only_failed: list[str] | None = None) -> dict:
    """Snapshot the checkout and queue the approved command for the local runner."""
    target = PARALLEL_TARGET if parallel else LOCAL_TARGET
    profile = profile_id(project.key, project.name, name, command)
    if only_failed:
        profile += ONLY_FAILED + save_failed(_node_ids(only_failed, command.directory))
    sha256 = _upload_copy(service, project, command)
    request_id = str(uuid.uuid4())
    service.create_test_request(
        request_id=request_id, snapshot_sha256=sha256, targets=[target], profile=profile, session_ref=session_ref)
    _start_runners(service.base_url, target)
    return {"status": "queued", "request_id": request_id, "project": project.name, "test": name,
            "runs_on": runs_on(command), **({"only_failed": len(only_failed)} if only_failed else {})}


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
    if ONLY_FAILED in str(view.get("profile")):
        out["scope"] = "only the tests that failed before; run the whole test before you call it passing"
    if len(jobs) == 1:
        jobs[0].pop("target")
        return {**jobs[0], **out}
    return {**out, "jobs": jobs}


def pytest_workers(result: dict | None) -> int | None:
    args = ((result or {}).get("resources") or {}).get("parallel_args_applied") or []
    return int(args[1]) if len(args) == 2 and args[0] == "-n" and args[1].isdigit() else None


def local_target(view: dict) -> dict | None:
    return next((job["target"] for job in view["jobs"] if job["target"] in (LOCAL_TARGET, PARALLEL_TARGET)), None)


def _view_or_waiting(load, request_id: str) -> tuple[dict | None, dict | None]:
    from mcp_server.issue_service import IssueAPIError
    try:
        return load(request_id), None
    except IssueAPIError as exc:
        waiting = TestStore().waiting(request_id) if exc.status_code == 404 else None
        if waiting is None:
            raise
        return None, waiting


def fetch_result(service, request_id: str, wait_s: float = 0, log_lines: int = 0, *,
                 load=None, sleep=time.sleep) -> dict:
    from mcp_server.local_runner import runner_problem
    load = load or service.get_test_request
    deadline = time.monotonic() + max(0.0, min(float(wait_s), 55.0))
    while True:
        view, waiting = _view_or_waiting(load, request_id)
        if view is not None:
            break
        if waiting["status"] not in ("needs_approval", "queued") or time.monotonic() >= deadline:
            return {**waiting, "request_id": request_id}
        sleep(WAITING_POLL_S)
    target = local_target(view)
    if view["state"] == "queued" and target:
        _start_runners(service.base_url, target)
    while view["state"] not in FINAL_STATES and time.monotonic() < deadline:
        sleep(1)
        view = load(request_id)
    out = describe(view)
    if view["state"] == "queued" and target and (
            problem := runner_problem(1 if target == PARALLEL_TARGET else 0)):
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
            if out["status"] in FINAL_STATES or out["status"] in ("rejected", "error"):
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

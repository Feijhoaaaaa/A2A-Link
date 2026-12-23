"""Read the local commit DAG without fetching or updating the checkout."""

import os
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Timer


CHANGES_SHOWN = 300  # uncommitted files listed by name; all are counted
FETCH_MARKER = "a2a-last-refresh"  # touched by git_refresh in the shared Git directory


def _git(path: Path, *args: str) -> str:
    # Ignore repository overrides inherited from a parent Git process.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    command = ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c",
               "log.showSignature=false", *args]
    with subprocess.Popen(command, cwd=path, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = Timer(10, proc.kill)
        timer.start()
        try:
            limit = 8 * 1024 * 1024
            output = proc.stdout.read(limit + 1)
            if len(output) > limit:
                proc.kill()
                raise ValueError("Git output exceeds the history limit")
            if proc.wait():
                raise ValueError("Git history unavailable")
        finally:
            timer.cancel()
    return output.decode("utf-8", errors="replace")


def _commits(raw, labels, remote):
    # With -z each numstat field starts with counts, a new header starts
    # with an empty field. Filenames can contain literal tabs and newlines.
    fields = iter(raw.split("\0"))
    commits = []
    for field in fields:
        if not field:
            continue
        if "\t" in field:
            added, deleted, path = field.split("\t", 2)
            commits[-1]["files"].append({
                "path": path, "added": 0 if added.strip() == "-" else int(added),
                "deleted": 0 if deleted == "-" else int(deleted),
            })
            continue
        sha = field.strip()
        parents = next(fields).split()
        author, date, title, body = (next(fields) for _ in range(4))
        # Date order still guarantees all children precede their parents.
        # A remote-tracking tip thus marks all visible ancestors in one pass.
        pushed = sha in remote
        if pushed:
            remote.update(parents)
        commits.append({
            "sha": sha, "parents": parents, "title": title, "body": body.rstrip("\n"),
            "author": author, "date": date, "refs": labels.get(sha, []),
            "pushed": pushed, "files": [],
        })
    return commits


def _optional(path, *args):
    try:
        return _git(path, *args).strip()
    except ValueError:
        return ""


def _default_branch(path, names):
    published = _optional(path, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    return next((n for n in (published, "origin/main", "origin/master", "main", "master")
                 if n in names), "")


def _foreign_owner(path):
    """True when Git refuses the folder because another account owns it."""
    try:
        result = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=path, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode != 0 and b"safe.directory" in result.stderr


def _compare(path, tips, default):
    """Count commits on each side of a local branch and its GitHub counterpart."""
    remote = {t["name"]: t["sha"] for t in tips if t["remote"]}

    def one(tip):
        base = "origin/" + tip["name"]
        base = base if base in remote else default if default in remote else ""
        if not base:
            return None
        if tip["sha"] == remote[base]:
            return {"base": base, "ahead": 0, "behind": 0}
        try:
            ahead, behind = _git(path, "rev-list", "--left-right", "--count",
                                 f"{tip['sha']}...{remote[base]}", "--").split()
        except ValueError:
            return None
        return {"base": base, "ahead": int(ahead), "behind": int(behind)}

    local = [t for t in tips if not t["remote"]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        for tip, result in zip(local, pool.map(one, local)):
            tip["compare"] = result


def _worktrees(path):
    """Map each branch checked out in another folder to that folder's name."""
    here = Path(_optional(path, "rev-parse", "--show-toplevel") or path).resolve()
    found = {}
    for block in _optional(path, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        entry = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        branch = entry.get("branch", "").removeprefix("refs/heads/")
        folder = Path(entry.get("worktree", ""))
        if branch and "prunable" not in entry and folder.resolve() != here:
            found[branch] = folder.name
    return found


def _uncommitted(path):
    """Return the number of uncommitted files and the first ones by name."""
    for untracked in ("all", "normal"):  # a huge new folder then counts as one entry
        try:
            raw = _git(path, "status", "--porcelain", "-z", "--no-renames",
                       f"--untracked-files={untracked}")
            break
        except ValueError:
            continue
    else:  # bare repository, or too slow to tell
        return None, []
    entries = [entry for entry in raw.split("\0") if entry]

    def status(code):
        if "U" in code or code in ("AA", "DD"):
            return "conflict"
        return "new" if code == "??" or "A" in code else "deleted" if "D" in code else "modified"
    return len(entries), [{"path": e[3:], "status": status(e[:2])} for e in entries[:CHANGES_SHOWN]]


def _fetched(path):
    """Time of the last successful fetch. A failed fetch leaves FETCH_HEAD empty."""
    common = _optional(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    times = []
    for name in ("FETCH_HEAD", FETCH_MARKER) if common else ():
        try:
            info = (Path(common) / name).stat()
        except OSError:
            continue
        if info.st_size:
            times.append(info.st_mtime)
    return datetime.fromtimestamp(max(times), timezone.utc).isoformat() if times else None


def git_history(cwd: str) -> dict:
    """Return up to 300 commits from a trusted absolute local project path.

    'pushed' reflects local remote-tracking refs, not a live network check.
    Local tips also carry 'compare' (commits only here / only on GitHub) and 'worktree'.
    Merge file counts compare the merge result with the first parent.
    """
    empty = {"head": "", "branches": {}, "commits": []}
    path = None
    try:
        path = Path(cwd)
        if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
            return empty
        path = path.resolve(strict=True)
        if path.drive.startswith("\\\\") or not path.is_dir():
            return empty
        refs = _git(path, "for-each-ref", "--format=%(objectname) %(committerdate:iso-strict) %(refname)",
                    "refs/heads", "refs/remotes", "refs/tags")
        branches, labels, remote, tips = {}, defaultdict(list), set(), []
        for line in refs.splitlines():
            sha, date, ref = line.split(" ", 2)
            _, kind, name = ref.split("/", 2)
            if kind == "remotes" and name.endswith("/HEAD"):
                continue
            if kind != "tags":
                tips.append({"name": name, "sha": sha, "date": date, "remote": kind == "remotes"})
            if kind == "heads":
                branches[name] = sha
            elif kind == "remotes":
                remote.add(sha)
            labels[sha].append(name)
        head = _git(path, "rev-parse", "--verify", "HEAD").strip()
        default = _default_branch(path, {t["name"] for t in tips})
        _compare(path, tips, default)
        folders = _worktrees(path)
        dirty, changes = _uncommitted(path)
        for tip in tips:
            if not tip["remote"]:
                tip["worktree"] = folders.get(tip["name"])
        raw = _git(path, "log", "--date-order", "--max-count=300", "--branches",
                   "--remotes", head, "--no-ext-diff", "--no-textconv", "--no-renames",
                   "--diff-merges=first-parent", "--encoding=UTF-8", "--numstat", "-z",
                   "--format=%x00%H%x00%P%x00%an%x00%aI%x00%s%x00%b", "--")
        return {"head": head, "branches": branches, "commits": _commits(raw, labels, remote),
                "tips": tips, "current": _optional(path, "symbolic-ref", "-q", "--short", "HEAD"),
                "default": default, "dirty": dirty, "changes": changes,
                "fetched": _fetched(path)}
    except (OSError, ValueError, RuntimeError, StopIteration, IndexError):
        if isinstance(path, Path) and path.is_dir() and _foreign_owner(path):
            return {**empty, "error": "Git refuses this folder because another account owns it. "
                    "If you trust it, add it to safe.directory in your Git settings."}
        return empty

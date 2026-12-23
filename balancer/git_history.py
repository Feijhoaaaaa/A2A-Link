"""Read the local commit DAG without fetching or updating the checkout."""

import os
import subprocess
from collections import defaultdict
from pathlib import Path
from threading import Timer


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


def git_history(cwd: str) -> dict:
    """Return up to 300 commits from a trusted absolute local project path.

    'pushed' reflects local remote-tracking refs, not a live network check.
    Merge file counts compare the merge result with the first parent.
    """
    empty = {"head": "", "branches": {}, "commits": []}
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
        raw = _git(path, "log", "--date-order", "--max-count=300", "--branches",
                   "--remotes", head, "--no-ext-diff", "--no-textconv", "--no-renames",
                   "--diff-merges=first-parent", "--encoding=UTF-8", "--numstat", "-z",
                   "--format=%x00%H%x00%P%x00%an%x00%aI%x00%s%x00%b", "--")
        return {"head": head, "branches": branches, "commits": _commits(raw, labels, remote),
                "tips": tips, "current": _optional(path, "symbolic-ref", "-q", "--short", "HEAD"),
                "default": _default_branch(path, {t["name"] for t in tips})}
    except (OSError, ValueError, RuntimeError, StopIteration, IndexError):
        return empty

"""On-demand GitHub reads for a trusted local project, using the user's gh login."""

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Timer

from .git_history import _git


_ORIGIN = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100})", re.ASCII | re.I,
)


def _gh(*args: str) -> list:
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1",
               GH_NO_UPDATE_NOTIFIER="1", GH_PAGER="", GH_SPINNER_DISABLED="1")
    with subprocess.Popen(["gh", *args], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = Timer(10, proc.kill)
        timer.start()
        try:
            limit = 512 * 1024
            output = proc.stdout.read(limit + 1)
            if len(output) > limit:
                proc.kill()
                raise ValueError
            if proc.wait():
                raise ValueError
        finally:
            timer.cancel()
    rows = json.loads(output)
    if not isinstance(rows, list) or len(rows) > 20:
        raise ValueError
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("url")).startswith("https://github.com/"):
            raise ValueError
    return rows


def github_summary(cwd: str) -> dict:
    """Get recent PRs, issues, runs and default-branch commits from GitHub.com."""
    try:
        path = Path(cwd)
        if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
            raise ValueError
        path = path.resolve(strict=True)
        if path.drive.startswith("\\\\") or not path.is_dir():
            raise ValueError
        # A local, operator-owned map supports exported checkouts without a remote.
        config = Path(os.getenv("A2A_LINK_HOME") or Path.home() / ".a2a_link") / "github-projects.json"
        aliases = json.loads(config.read_text(encoding="utf-8-sig")) if config.is_file() else {}
        if not isinstance(aliases, dict):
            raise ValueError
        mapped = aliases.get(path.as_posix())
        origin = ("https://github.com/" + str(mapped) if mapped else
                  _git(path, "config", "--local", "--get", "remote.origin.url").strip())
        match = _ORIGIN.fullmatch(origin.removesuffix("/").removesuffix(".git"))
        if not match or match[1].split("/")[1] in (".", ".."):
            raise ValueError
        repo = match[1]
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Configure a GitHub.com origin or a local github-projects.json mapping.") from None

    common = ("--repo", "github.com/" + repo, "--limit", "20", "--json")
    calls = {
        "prs": ("pr", "list", "--state", "all", *common, "number,title,url,state,headRefName"),
        "issues": ("issue", "list", "--state", "all", *common, "number,title,url,state"),
        "runs": ("run", "list", *common, "displayTitle,url,status,conclusion"),
        "commits": ("api", "--method", "GET", "--hostname", "github.com",
                    f"repos/{repo}/commits?per_page=20", "--jq",
                    r'[.[] | {sha, title: (.commit.message | split("\n")[0]), url: .html_url}]'),
    }
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {key: pool.submit(_gh, *args) for key, args in calls.items()}
            return {"repo": repo, **{key: job.result() for key, job in jobs.items()}}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise ValueError("GitHub unavailable. Check gh authentication and repository access.") from None

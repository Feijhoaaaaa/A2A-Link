"""Update a project's copy of its GitHub branches. Files and local branches stay untouched."""

import os
import subprocess
from pathlib import Path
from threading import Lock

from .git_history import FETCH_MARKER, _git, _optional
from .github_summary import _ORIGIN

_PROTOCOLS = "https:ssh"
_lock = Lock()  # parallel fetches of one repository would fail on Git's own ref locks


def _check_origin(path: Path) -> None:
    origin = _optional(path, "remote", "get-url", "origin")
    if not _ORIGIN.fullmatch(origin.removesuffix("/").removesuffix(".git")):
        raise ValueError("This project has no GitHub.com origin to refresh from.")


def _network_git(path: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    # Sign-in windows and password prompts must not appear from a background server.
    env.update(GIT_ALLOW_PROTOCOL=_PROTOCOLS, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
               GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10")
    subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=path, env=env, check=True,
                   timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def refresh(cwd: str) -> None:
    """Fetch origin's branches into refs/remotes/origin and drop the ones deleted there."""
    path = Path(cwd)
    _check_origin(path)
    with _lock:
        try:
            # The explicit refspec overrides a configured one that could rewrite local branches.
            _network_git(path, "fetch", "--prune", "--no-tags", "--no-prune-tags", "--no-write-fetch-head",
                         "--no-recurse-submodules", "--no-auto-maintenance", "--refmap=", "origin",
                         "+refs/heads/*:refs/remotes/origin/*")
        except (OSError, subprocess.SubprocessError):
            raise ValueError("GitHub could not be reached. Check your connection and Git sign-in. "
                             "The tree shows the last known state.") from None
        try:
            _network_git(path, "remote", "set-head", "origin", "--auto")
        except (OSError, subprocess.SubprocessError):
            pass  # the default branch then falls back to main or master
        common = _optional(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        try:
            (Path(common) / FETCH_MARKER).write_text("A2A Link refreshed the GitHub branches.\n")
        except OSError:
            pass

"""Local project registry. No browser input is interpreted as a filesystem path."""
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from balancer import settings
from balancer.git_history import git_history
from balancer.tasklog import log_path


@lru_cache(maxsize=2048)
def recorded_directory(path):
    """Look only at the delegation header, never private conversation files."""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream.read(4096).splitlines()[:5]:
                match = re.match(r"^\[[0-9:]+\] working directory: (.+)", line)
                if match:
                    return match[1].split(" (worktree, branch ", 1)[0]
    except OSError:
        pass
    return None


def _git(folder, *args):
    try:
        done = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL, timeout=10,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


@lru_cache(maxsize=512)
def repository(folder):
    """The main checkout behind a folder, and the address the repository was cloned from."""
    common = _git(folder, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None, ""
    address = re.sub(r"(?:\.git)?/*$", "", _git(folder, "remote", "get-url", "origin")).casefold()
    return Path(os.path.normpath(common)).parent, address


def install_console(app, static):
    default = {"A2A Link": str(static.parent.parent)}
    projects, roots = {}, []

    def load():
        nonlocal projects, roots
        found = settings.projects() or default
        if not isinstance(found, dict) or not all(
            name and "/" not in name and name not in (".", "..", "Unassigned")
            and isinstance(path, str) and Path(path).is_absolute()
            and not path.startswith(("//", chr(92)*2))
            for name, path in found.items()
        ):
            raise ValueError("A2A_LINK_PROJECTS must map project names to absolute local directories")
        projects = found
        roots = sorted(((Path(os.path.normpath(p)), n) for n, p in found.items()),
                       key=lambda item: len(item[0].parts), reverse=True)

    load()

    def project_for(source=None, *, task_id=None):
        if task_id:
            try:
                source = recorded_directory(log_path(task_id))
            except ValueError:
                return "Unassigned"
        if not isinstance(source, str) or not source:
            return "Unassigned"
        path = Path(os.path.normpath(source))
        if task_id and path.name.endswith("-" + task_id):
            repo = path.name[:-(len(task_id)+1)]
            names = [name for root, name in roots if root.name.casefold() == repo.casefold()]
            if len(names) == 1:
                return names[0]
        direct = next((name for root, name in roots if path.is_relative_to(root)), None)
        return direct or by_repository(str(path)) or "Unassigned"

    def by_repository(folder):
        """Worktrees and other clones of a project can be anywhere on the disk."""
        main, address = repository(folder)
        if main is None:
            return None
        for root, name in roots:
            if main.is_relative_to(root):
                return name
        same = [name for root, name in roots if address and repository(str(root))[1] == address]
        named = [name for name in same if name.casefold() == address.rsplit("/", 1)[-1]]
        return (same if len(same) == 1 else named or [None])[0]

    def checkout(name):
        if name not in projects:
            raise HTTPException(404, "Unknown project")
        return projects[name]

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(static / "a2a.ico", media_type="image/x-icon")

    @app.get("/projects")
    def list_projects():
        try:
            load()  # projects added since the start
        except (OSError, ValueError):
            pass  # keep the last valid list while the file is broken
        return {"projects": list(projects)}

    @app.get("/projects/{name}/git")
    def history(name: str):
        return git_history(checkout(name))

    @app.post("/projects/{name}/git/refresh")
    def refresh_history(name: str):
        from balancer.git_refresh import refresh
        path = checkout(name)
        try:
            refresh(path)
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc
        return git_history(path)

    @app.get("/projects/{name}/github")
    def github(name: str):
        from balancer.github_summary import github_summary
        try:
            return github_summary(checkout(name))
        except ValueError as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/", include_in_schema=False)
    @app.get("/docs", include_in_schema=False)
    @app.get("/redoc", include_in_schema=False)
    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard():
        page = (static / "dashboard.html").read_text(encoding="utf-8")
        for part in ("graph", "terminal", "explorer", "console"):
            fragment = (static / f"{part}.html").read_text(encoding="utf-8")
            page = page.replace(f"<!-- {part} -->", fragment)
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    return project_for

"""Operator settings shared by every way of starting the balancer.

$A2A_LINK_HOME/balancer.json: {"projects": {"Name": "C:/path"}, "read_codex_usage": true,
"database": "C:/path/a2a_link.db"}.
Environment variables take precedence.
"""
import json
import os
import subprocess
from pathlib import Path

from balancer import tasklog


def _file() -> dict:
    path = tasklog.home() / "balancer.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def projects():
    value = os.environ.get("A2A_LINK_PROJECTS")
    return json.loads(value) if value else _file().get("projects")


def add_project(folder: str, name: str | None = None) -> str:
    """Save the repository containing folder in balancer.json and return its project name."""
    if os.environ.get("A2A_LINK_PROJECTS"):
        raise ValueError("A2A_LINK_PROJECTS is set and overrides balancer.json; add the project there.")
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=folder, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    if result.returncode:
        raise ValueError(f"Git cannot open {folder}: {result.stderr.strip()}")
    root = Path(result.stdout.strip()).resolve()
    name = (name or root.name).strip()
    if not name or "/" in name or name in (".", "..", "Unassigned"):
        raise ValueError(f"Invalid project name: {name!r}")
    data = _file()
    saved = data.setdefault("projects", {})
    if name in saved:
        if Path(saved[name]).resolve() == root:
            return name
        raise ValueError(f"Project {name!r} already points to {saved[name]}; choose another --name.")
    saved[name] = root.as_posix()
    path = tasklog.home() / "balancer.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(path.name + ".new")
    draft.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)
    return name


def database() -> str:
    """The task database; a relative path belongs to the directory the caller starts from."""
    return os.environ.get("A2A_LINK_DB") or _file().get("database") or "a2a_link.db"


def read_codex_usage() -> bool:
    value = os.environ.get("A2A_LINK_READ_CODEX_USAGE")
    return value == "1" if value else _file().get("read_codex_usage") is True

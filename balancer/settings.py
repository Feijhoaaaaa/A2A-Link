"""Operator settings shared by every way of starting the balancer.

$A2A_LINK_HOME/balancer.json: {"projects": {"Name": "C:/path"}, "read_codex_usage": true,
"database": "C:/path/a2a_link.db"}.
Environment variables take precedence.
"""
import json
import os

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


def database() -> str:
    """The task database; a relative path belongs to the directory the caller starts from."""
    return os.environ.get("A2A_LINK_DB") or _file().get("database") or "a2a_link.db"


def read_codex_usage() -> bool:
    value = os.environ.get("A2A_LINK_READ_CODEX_USAGE")
    return value == "1" if value else _file().get("read_codex_usage") is True

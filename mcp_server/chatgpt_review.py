"""One-use, local consent for a specific ChatGPT request."""
import json
import os
import re
import time
import uuid
from pathlib import Path

import click

from balancer.db import write_tx
from mcp_server.delegate import DelegationManager
from mcp_server.worktree import git


MAX_PENDING = 10
TTL_S = 600


def _config_path():
    return Path(os.environ.get("A2A_LINK_HOME") or Path.home() / ".a2a_link") / "chatgpt.json"


def _config():
    path = _config_path()
    if not path.exists():
        return {}
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return config


def policy():
    """Project names ChatGPT may ask for; empty unless the local config enables delegation."""
    config = _config()
    if config.get("allow_delegation") is not True:
        return {}
    projects = config.get("projects")
    if not isinstance(projects, dict) or not all(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key) and isinstance(value, str)
        and Path(value).is_absolute() for key, value in projects.items()
    ):
        raise ValueError("projects must map project names to absolute Git repository paths")
    return projects


def project_root(project):
    configured = policy().get(project)
    if not configured:
        raise ValueError("Delegation is disabled for this project")
    root = Path(configured).resolve(strict=True)
    rc, top, _ = git(["rev-parse", "--show-toplevel"], str(root))
    if rc or Path(top).resolve() != root:
        raise ValueError("Project must be a Git repository root")
    if Path(__file__).resolve().is_relative_to(root):
        raise ValueError("The A2A-Link installation cannot be a delegation project")
    # A delegated agent must not be able to edit its own permissions or consent records.
    if any(path.resolve().is_relative_to(root) for path in (_config_path(), Path(database()))):
        raise ValueError("chatgpt.json and the balancer database must be outside the project")
    return str(root)


def database():
    path = Path(_config().get("database") or os.environ.get("A2A_LINK_DB", ""))
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Set \"database\" in chatgpt.json (or A2A_LINK_DB) to the absolute path of "
                         "the running balancer's database")
    return str(path)


def visible(text):
    """Escape control, ANSI, bidi and zero-width characters; keep readable text as it is."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                   for c in text)


def describe(row):
    """The full request as shown for consent. Every prompt line is prefixed, so none can pose
    as another field."""
    lines = [f"{label}: {visible(row[key])}" for label, key in
             (("Agent", "agent"), ("Project", "project"), ("Directory", "cwd"))]
    lines += ["Isolation: separate Git worktree from the last commit", "Task:"]
    return "\n".join(lines + ["  | " + visible(line) for line in row["prompt"].split("\n")])


def pending():
    with write_tx(database()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,agent,project FROM chatgpt_requests WHERE state='pending' AND expires_at>? "
            "ORDER BY created_at", (time.time(),))]


def submit(agent, project, prompt, fetch):
    cwd = project_root(project)
    if agent not in {"claude", "codex"} or not prompt.strip() or len(prompt) > 16000:
        raise ValueError("Invalid delegation request")
    now = int(time.time())
    request_id = uuid.uuid4().hex
    db = database()
    fetch("/chatgpt/status")  # fail before storing anything when the balancer is down or outdated
    with write_tx(db) as conn:
        waiting = conn.execute("SELECT count(*) FROM chatgpt_requests WHERE state='pending' "
                               "AND expires_at>?", (now,)).fetchone()[0]
        if waiting >= MAX_PENDING:
            raise ValueError(f"{waiting} requests are already waiting for review on the host")
        conn.execute("INSERT INTO chatgpt_requests "
                     "(id,agent,project,cwd,prompt,created_at,expires_at) VALUES (?,?,?,?,?,?,?)",
                     (request_id, agent, project, cwd, prompt, now, now + TTL_S))
    try:
        fetch(f"/chatgpt/requests/{request_id}")
    except Exception as exc:
        with write_tx(db) as conn:
            conn.execute("UPDATE chatgpt_requests SET state='failed' WHERE id=?", (request_id,))
        raise ValueError("The balancer does not see this request; it probably uses a different "
                         "database than the ChatGPT profile") from exc
    return {"request_id": request_id, "state": "pending", "expires_at": now + TTL_S,
            "review": f"a2a-chatgpt review {request_id}"}


def review(request_id, url, confirm):
    db = database()
    with write_tx(db) as conn:
        row = conn.execute("SELECT * FROM chatgpt_requests WHERE id=?", (request_id,)).fetchone()
    if not row or row["state"] != "pending" or row["expires_at"] <= time.time():
        raise ValueError("Unknown, expired or already reviewed request")
    approved = confirm(describe(row))
    if approved and project_root(row["project"]) != row["cwd"]:
        raise ValueError("Project path changed since this request was created")
    with write_tx(db) as conn:
        claimed = conn.execute("UPDATE chatgpt_requests SET state=?, reviewed_at=? "
                               "WHERE id=? AND state='pending' AND expires_at>?",
                               ("approved" if approved else "denied", int(time.time()),
                                request_id, time.time())).rowcount
    if not claimed:
        raise ValueError("Request expired or was already reviewed")
    if not approved:
        return {"state": "denied"}
    # Consume before launching. An interrupted review must never launch a second job on retry.
    manager = DelegationManager(url)
    try:
        job = manager.start(row["agent"], row["prompt"], row["cwd"], isolation="worktree")
    except Exception:
        with write_tx(db) as conn:
            conn.execute("UPDATE chatgpt_requests SET state='failed' WHERE id=?", (request_id,))
        raise
    task_id = job.get("task_id")
    with write_tx(db) as conn:
        conn.execute("UPDATE chatgpt_requests SET state=?, task_id=? WHERE id=?",
                     ("submitted" if task_id else "failed", task_id, request_id))
    if task_id:
        click.echo(f"Task {task_id}", err=True)
        while job["status"] in ("in_progress", "stopping"):
            job = manager.wait(task_id, 30)
    return job

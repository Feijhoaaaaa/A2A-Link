"""Project tests that wait for the user's approval, shown on the dashboard's Test jobs page."""
from __future__ import annotations

import threading
from typing import Literal

from fastapi import HTTPException, Request

from balancer.user_commands import dashboard_only


def waiting_tests() -> list[dict]:
    from mcp_server.project_tests import TestCommand, TestCommandError, TestStore, runs_on  # it imports this package
    try:
        pending = TestStore().pending()
    except (TestCommandError, OSError):  # one broken file must not stop the live view
        return []
    return [{"id": key, "starts": bool(raw.get("runs")), "include": raw.get("include", []), "runs_on": runs_on(TestCommand.load(raw)), **{field: raw[field] for field in ("project", "name", "command", "directory", "timeout_s")}}
            for key, raw in pending.items()]


def test_projects() -> list[dict]:
    from mcp_server.project_tests import TestCommandError, TestStore
    try:
        return TestStore().projects()
    except (TestCommandError, OSError):
        return []


test_projects.__test__ = False


def register_test_approvals(app) -> None:
    @app.post("/test-approvals/{proposal}/{action}")
    def decide(proposal: str, action: Literal["approve", "reject", "trust"], request: Request):
        dashboard_only(request)
        from mcp_server.project_tests import TestCommandError, TestStore, start_runs
        store = TestStore()
        try:
            if proposal not in store.pending():
                raise HTTPException(404, "This test no longer waits for approval.")
            runs = {"approve": store.approve, "reject": store.reject, "trust": store.trust_project_of}[action](proposal)
        except TestCommandError as exc:
            raise HTTPException(409, str(exc)) from None
        # The runs are requested from this server, so the answer must not wait for them.
        threading.Thread(target=start_runs, args=(runs or [],), daemon=True).start()
        return {"status": "rejected" if action == "reject" else "approved"}

    @app.post("/test-projects/{project_id}/{action}")
    def decide_project(project_id: str, action: Literal["trust", "ask"], request: Request):
        dashboard_only(request)
        from mcp_server.project_tests import TestCommandError, TestStore, start_runs
        try:
            runs = TestStore().set_trusted(project_id, action == "trust")
        except TestCommandError as exc:
            raise HTTPException(409, str(exc)) from None
        threading.Thread(target=start_runs, args=(runs,), daemon=True).start()
        return {"trusted": action == "trust"}

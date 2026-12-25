import asyncio
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Callable, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from balancer import repository as repo
from balancer import settings
from balancer.console import install_console
from balancer.delegation_profiles import plan
from balancer.codex_usage import codex_windows
from balancer.tasklog import read_tail
from balancer.db import get_connection, init_schema, write_tx
from balancer.router import ProfileError, choose_agent, resolve_profile
from balancer.test_jobs_api import TrustBoundaryMiddleware, register_test_job_routes
from balancer.test_approvals import register_test_approvals, test_projects, waiting_tests
from balancer.user_commands import CommandDesk, register_user_commands
from mcp_server.cli_executor import resolve_executable

DEFAULT_AGENTS = ["claude", "codex"]
ORPHAN_AFTER_S = 60  # a live worker reports about once per second
STATIC_DIR = Path(__file__).parent / "static"


class ChatHandle(BaseModel):
    adapter_type: Literal["claude", "codex"]
    session_id: str = Field(pattern=r"^[A-Za-z0-9-]{1,64}$")
    cwd: str | None = Field(None, max_length=4096)


class Selection(BaseModel):
    parent_chat: ChatHandle | None = None  # the chat that delegated the task
    source_dir: str | None = Field(None, max_length=4096)
    title: str | None = Field(None, max_length=160)
    profile: str | None = None
    model: str | None = None
    effort: str | None = None
    selection_reason: str | None = Field(None, max_length=1000)
    orchestrator: str | None = Field(None, max_length=80)
    continues: str | None = Field(None, max_length=64)  # an earlier delegation whose session goes on


class StopRequest(BaseModel):
    reason: str = Field("", max_length=500)
    by: Literal["user", "agent"] = "user"  # agent: the one that delegated the task


class Progress(BaseModel):
    metadata: dict = Field(default_factory=dict)


class TaskIn(BaseModel):
    selection: Selection | None = None
    description: str = Field(min_length=1)
    model_hint: str = ""
    required_capability: str | None = None


class ClaimIn(BaseModel):
    agent: str = Field(min_length=1)


class FailIn(Progress):
    error: str
    stop_failed: bool = False


class CompleteIn(Progress):
    result: str | None = None


class IncidentIn(BaseModel):
    agent: str
    kind: str
    detail: str


class UsageIn(BaseModel):
    agent: str
    pct_used: float | None = Field(default=None, ge=0, le=100)
    window_started_at: str | None = None
    weekly_pct_used: float | None = Field(default=None, ge=0, le=100)
    weekly_resets_at: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def has_usage_window(self):
        if self.pct_used is None and self.weekly_pct_used is None:
            raise ValueError("at least one usage window is required")
        if (self.pct_used is None) != (self.window_started_at is None):
            raise ValueError("pct_used and window_started_at must be provided together")
        return self


class CapabilitiesIn(BaseModel):
    capabilities: list[str]


# --- issue MVP request bodies (unknown fields are rejected with 422) -----------------

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
Key = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,32}$")]
Text = Annotated[str, StringConstraints(min_length=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProfileIn(_Strict):
    model: str | None = None
    effort: str | None = None


class IssueIn(_Strict):
    request_id: Text
    title: Text
    goal: Text
    acceptance: list[str] = Field(default_factory=list)
    cwd: Text
    base_sha: Sha
    opened_from: Literal["claude", "codex"]
    participants: list[Key] = Field(default_factory=lambda: ["claude", "codex"], min_length=1)


class HandleIn(_Strict):
    adapter_type: Literal["claude", "codex"]
    session_id: Text
    cwd: Text


class HandlePutIn(_Strict):
    generation: int
    attempt_id: str | None = None
    handle: HandleIn


class GenerationHandoffIn(_Strict):
    claim: Text
    evidence: Text
    correction: Text
    decision: Text


class GenerationIn(_Strict):
    expected_generation: int
    reason: Literal["resume_failed", "cwd_changed", "start_lost", "manual",
                    "context_threshold", "repeated_error"]
    expected_version: int
    handoff: GenerationHandoffIn | None = None

    @model_validator(mode="after")
    def issue_replacements_need_handoff(self):
        if self.reason in ("context_threshold", "repeated_error") and self.handoff is None:
            raise ValueError(f"{self.reason} requires a structured handoff")
        return self


class MessageIn(_Strict):
    message_id: Text
    kind: Literal["start", "continue"] = "continue"
    round_id: Text
    generation: int
    requested_profile: ProfileIn = Field(default_factory=ProfileIn)
    # where requested_profile came from (POST /profiles/resolve); null when it was not resolved
    profile_source: Literal["user_override", "task_type", "executor_default"] | None = None
    owner: Text
    prompt: Text


class ProfileResolveIn(_Strict):
    agent: Literal["claude", "codex"]
    task_type: Literal["simple", "feature", "design"]
    user_override: ProfileIn | None = None


class ProcessIdentityIn(BaseModel):
    model_config = ConfigDict(extra="allow")
    host: Text
    pid: int
    start_time: Text
    platform: str | None = None
    group: str | None = None


class ProcessIn(_Strict):
    owner: Text
    process_identity: ProcessIdentityIn


class OwnerIn(_Strict):
    owner: Text


class TerminationIn(_Strict):
    owner: Text
    process_identity: ProcessIdentityIn | None = None
    method: Literal["exited", "terminated", "never_started"]
    observed_at: str | None = None


class ResultIn(_Strict):
    owner: Text
    status: Literal["done", "failed"]
    text: str | None = None
    exit_code: int | None = None
    confirmed_profile: ProfileIn | None = None
    context: dict | None = None
    limits: dict | None = None
    error: str | None = None


class RetryIn(_Strict):
    expected_attempt: Text
    owner: Text


class AbandonIn(_Strict):
    expected_attempt: Text


class ProposalIn(_Strict):
    round_id: Text
    by: Literal["claude", "codex", "coordinator"]
    text: Text
    expected_version: int


class RevisionIn(_Strict):
    text: Text
    expected_proposal_version: int
    expected_version: int


class ReadyIn(_Strict):
    round_id: Text
    generation: int
    attempt_id: Text
    source_commit_sha: Sha
    expected_base_sha: Sha
    expected_version: int


class DecisionIn(_Strict):
    round_id: Text
    proposal_id: Text
    proposal_version: int
    kind: Literal["accept", "reject", "request_changes", "new_round"]
    by: Literal["claude", "codex", "coordinator"]
    note: str | None = None
    expected_version: int


class IntegrationIn(_Strict):
    integration_request_id: Text
    round_id: Text
    proposal_id: Text
    proposal_version: int
    source_shas: dict[Key, Sha]
    expected_base_sha: Sha
    verification_argv: list[str]
    owner: Text
    expected_version: int


class TakeoverIn(_Strict):
    expected_owner: Text
    owner: Text
    expected_stage: Text


class CandidateIn(_Strict):
    owner: Text
    status: Literal["merged", "conflict"]
    candidate_sha: Sha | None = None
    output: dict | None = None
    detail: str | None = None


class TestsIn(_Strict):
    owner: Text
    tested_sha: Sha
    argv: list[str]
    status: Literal["pass", "fail"]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    duration_s: float | None = None


class AdvanceIn(_Strict):
    owner: Text
    expected_version: int


class IntegrationResultIn(_Strict):
    owner: Text
    status: Literal["advanced", "failed"]
    new_base_sha: Sha | None = None
    error: str | None = None
    ref_update_output: dict | None = None


class CloseIn(_Strict):
    reason: Text
    expected_version: int


def _task_dict(row) -> dict:
    data = {k: row[k] for k in ("id", "description", "status", "agent", "model_hint",
                                "error", "retry_count", "created_at", "updated_at")}
    if row["delegation"]:
        data["description"] = data["description"][:500]
        meta = json.loads(row["delegation"])
        data.update({k: meta[k] for k in ("title", "model", "confirmed_model", "tokens",
                                         "observed_cost", "unit", "project", "profile",
                                         "confirmed_effort", "message_count", "tool_count", "cost_partial",
                                         "continues") if k in meta})
    return data


def _task_full(row) -> dict:
    data = {**_task_dict(row), "result": row["result"], "description": row["description"]}
    if row["delegation"]:
        meta = json.loads(row["delegation"])
        meta.pop("rates", None)
        data.update(meta)
    if row["status"] in ("stopping", "cancelled"):
        by = data.get("cancelled_by", "user")
        data.update(reason=row["stop_reason"], cancelled_by=by, retry_allowed=by == "agent")
    return data


def create_app(db_path: str, agents: list[str] | None = None, *,
               clock: Callable[[], datetime] | None = None,
               attempt_ttl_s: int | None = None, test_job_store=None) -> FastAPI:
    read_codex_usage = settings.read_codex_usage()
    agents = agents or DEFAULT_AGENTS
    clock = clock or (lambda: datetime.now(timezone.utc))
    if attempt_ttl_s is None:
        attempt_ttl_s = int(os.environ.get("A2A_LINK_ATTEMPT_TTL_S", "900"))
    conn = get_connection(db_path)
    init_schema(conn)
    lock = threading.Lock()

    desk = CommandDesk()
    last_report: dict[str, float] = {}  # task ID -> when its worker last reported
    stop_asked: dict[str, float] = {}

    @asynccontextmanager
    async def lifespan(_app):
        with write_tx(db_path) as recovery_conn:
            repo.reconcile_expired_test_job_leases(recovery_conn, repo.ts(clock()))
        try:
            yield
        finally:
            desk.close()

    app = FastAPI(title="A2A_Link balancer", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.server = None  # set by balancer.serving.local_server
    app.state.owns_process = False
    project_for = install_console(app, STATIC_DIR)
    # Only runner routes may be reached from the tailnet; everything else is direct loopback.
    app.add_middleware(TrustBoundaryMiddleware)

    @app.exception_handler(repo.ApiError)
    async def _api_error(request: Request, exc: repo.ApiError):
        # RFC 9110: a 401 names the scheme the client must use (runner/admin bearer tokens).
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return JSONResponse(exc.body(), status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(("/issues", "/profiles", "/test-snapshots", "/test-requests",
                                        "/test-jobs", "/test-deliveries", "/runners")):
            return JSONResponse({"error": "validation_error", "detail": "invalid request body",
                                 "errors": json.loads(json.dumps(exc.errors(), default=str))},
                                status_code=422)
        if request.url.path.startswith("/user-commands"):  # never echo what the user typed
            return JSONResponse({"detail": "invalid request body"}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    def run(fn) -> JSONResponse:
        """One request = one BEGIN IMMEDIATE transaction on its own connection.

        Correctness comes from the database (transaction, compare-and-swap, unique
        indexes), not from the in-process lock, so any number of balancer processes
        can share one SQLite file.
        """
        now_dt = clock()
        now = repo.ts(now_dt)
        lease_until = repo.ts(now_dt + timedelta(seconds=attempt_ttl_s))
        with write_tx(db_path) as c:
            repo.expire_leases(c, now)
            status, body = fn(c, now, lease_until)
        return JSONResponse(body, status_code=status)

    def usage_view() -> list[dict]:
        """Usage windows: Codex from session files, Claude from rate-limit events."""
        codex = codex_windows() if read_codex_usage else []
        with lock:
            for w in codex:
                if w["window"] == "5h":  # keep the router's view current too
                    started = datetime.fromtimestamp((w["resets_at"] or time.time()) - 5 * 3600,
                                                     timezone.utc).isoformat()
                    repo.report_usage(conn, "codex", w["pct_used"], started, now=w["updated_at"])
            rows, now = [], clock().timestamp()
            for r in repo.list_usage(conn):
                if r["pct_used"] is not None:
                    row = {"agent": r["agent"], "window": "5h", "pct_used": r["pct_used"],
                           "resets_at": None, "updated_at": r["updated_at"], "expired": False}
                    try:
                        row["resets_at"] = datetime.fromisoformat(r["window_started_at"]).timestamp() + 5 * 3600
                    except (TypeError, ValueError):
                        pass
                    if row["resets_at"] and row["resets_at"] < now:
                        row.update(pct_used=0.0, expired=True)
                    rows.append(row)
                if r["weekly_pct_used"] is not None:
                    expired = bool(r["weekly_resets_at"] and r["weekly_resets_at"] < now)
                    weekly_pct = 0.0 if expired else r["weekly_pct_used"]
                    rows.append({"agent": f'{r["agent"]} (7d)', "window": "7d",
                                 "pct_used": weekly_pct, "resets_at": r["weekly_resets_at"],
                                 "updated_at": r["weekly_updated_at"], "expired": expired})
        by_agent = {r["agent"]: r for r in rows}
        for w in codex:
            by_agent[w["agent"]] = {k: w[k] for k in ("agent", "window", "pct_used", "resets_at",
                                                    "updated_at", "expired")}
        return sorted(by_agent.values(), key=lambda r: r["agent"])

    def issues_view() -> list[dict]:
        try:
            with write_tx(db_path) as c:
                repo.expire_leases(c, repo.ts(clock()))
                return [repo.issue_snapshot(c, i) for i in repo.list_issue_ids(c)]
        except Exception:  # the v1 dashboard data must never fail because of v2 data
            return []

    def test_requests_rev() -> str | None:
        """Changes whenever the test-request list does, so the dashboard need not poll it."""
        try:
            with write_tx(db_path) as c:
                rows = (test_job_store or repo).list_test_requests(c, 50)
            return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()[:16]
        except Exception:  # the task stream must never fail because of test-job data
            return None

    def settle_orphans() -> None:
        """Finish stop requests whose worker is gone. Call with the lock held."""
        now = time.monotonic()
        for row in repo.list_tasks(conn, "stopping"):
            asked = stop_asked.setdefault(row["id"], now)  # also after a server restart
            if now - max(asked, last_report.get(row["id"], asked)) >= ORPHAN_AFTER_S:
                conn.execute("UPDATE tasks SET error=? WHERE id=?",
                             ("The session that ran this agent is gone. Whether the agent itself "
                              "stopped could not be confirmed.", row["id"]))
                record_stop(row)

    def snapshot() -> dict:
        usage = usage_view()
        with lock:
            settle_orphans()
            data = {
                "tasks": [_task_dict(r) for r in repo.list_tasks(conn)],
                "usage": usage,
                "incidents": [dict(r) for r in repo.list_incidents(conn)],
            }
        for task in data["tasks"]:
            if task.get("project") in (None, "", "Unassigned"):  # the project may have been added later
                task["project"] = project_for(task_id=task["id"])
        data["test_requests_rev"] = test_requests_rev()
        data["issues"] = issues_view()
        data["user_commands"] = desk.overview()
        data["waiting_tests"] = waiting_tests()
        data["test_projects"] = test_projects()
        for item in data["issues"]:
            item["issue"]["project"] = project_for(item["issue"].get("cwd"))
        return data

    @app.get("/usage")
    def get_usage():
        return usage_view()

    @app.get("/chatgpt/status")
    def agent_status():
        with lock:
            active = repo.list_tasks(conn, "in_progress")
            return {"balancer": "online", "agents": [
                {"agent": name, "cli_on_path": resolve_executable(name) is not None,
                 "active_tasks": sum(t["agent"] == name for t in active)} for name in agents]}

    @app.get("/issues")
    def list_issues():
        with lock:
            return [dict(row) for row in conn.execute(
                "SELECT id,title,state,updated_at FROM issues ORDER BY updated_at DESC LIMIT 50")]

    @app.get("/chatgpt/requests/{request_id}")
    def chatgpt_request_status(request_id: str):
        with lock:
            row = conn.execute("SELECT id,agent,project,state,expires_at,reviewed_at,task_id "
                               "FROM chatgpt_requests WHERE id=?", (request_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Unknown ChatGPT request")
        data = dict(row)
        if data["state"] == "pending" and data["expires_at"] <= time.time():
            data["state"] = "expired"
        return data

    def resumable(body) -> dict:
        """Metadata of the delegation to continue; its model settings are used again."""
        row = repo.get_task(conn, body.selection.continues)
        old = json.loads(row["delegation"]) if row and row["delegation"] else {}
        if not old.get("session_id") or row["agent"] != body.model_hint:
            raise ValueError("this delegation has no saved session to continue")
        if row["status"] == "cancelled" and old.get("cancelled_by") != "agent":
            raise ValueError("the user stopped this delegation; it may not be continued")
        if conn.execute("SELECT 1 FROM tasks WHERE status IN ('in_progress','stopping') AND "
                        "json_extract(delegation,'$.session_id')=?", (old["session_id"],)).fetchone():
            raise ValueError("this session is still working; wait for its result or cancel it first")
        body.selection.profile, body.selection.model = old["profile"], old["model"]
        body.selection.effort = old["effort"]
        body.selection.title = body.selection.title or old.get("title")
        body.selection.selection_reason = f"Continues {row['id']}"
        return old

    @app.post("/tasks", status_code=201)
    def create_task(body: TaskIn):
        task_id = uuid.uuid4().hex[:12]
        windows = usage_view() if body.selection else []
        with lock:
            meta = None
            if body.selection:
                try:
                    earlier = resumable(body) if body.selection.continues else None
                    meta = plan(conn, body.model_hint, body.description, body.selection, windows)
                    meta["project"] = project_for(body.selection.source_dir)
                    if body.selection.parent_chat:
                        meta["parent_chat"] = body.selection.parent_chat.model_dump()
                    if earlier:
                        meta.update(continues=body.selection.continues, session_id=earlier["session_id"],
                                    project=earlier.get("project") or meta["project"])
                except (ProfileError, KeyError, TypeError, ValueError, AttributeError) as exc:
                    raise HTTPException(422, str(exc)) from exc
            suggested = choose_agent(conn, agents, body.required_capability)
            if body.required_capability and not any(
                repo.has_capability(conn, a, body.required_capability) for a in agents
            ):
                repo.add_task(conn, task_id, body.description, body.model_hint,
                              status="blocked", error="missing-capability")
                return {"id": task_id, "status": "blocked", "agent": None,
                        "error": "missing-capability"}
            repo.add_task(conn, task_id, body.description, body.model_hint)
            if meta:
                conn.execute("UPDATE tasks SET delegation=? WHERE id=?", (json.dumps(meta), task_id))
                return {"id": task_id, "status": "pending", "agent": body.model_hint, "selection": meta}
        return {"id": task_id, "status": "pending", "agent": suggested}

    @app.get("/tasks")
    def get_tasks(status: str | None = None):
        with lock:
            return [_task_dict(r) for r in repo.list_tasks(conn, status)]

    def _require(task_id: str):
        if repo.get_task(conn, task_id) is None:
            raise HTTPException(404, f"task {task_id!r} not found")

    @app.post("/tasks/{task_id}/claim")
    def claim(task_id: str, body: ClaimIn):
        with lock:
            _require(task_id)
            return {"claimed": repo.claim_task(conn, task_id, body.agent)}

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str):
        with lock:
            settle_orphans()
            _require(task_id)
            task = _task_full(repo.get_task(conn, task_id))
        if task.get("project") in (None, "", "Unassigned"):  # the project may have been added later
            task["project"] = project_for(task_id=task_id)
        return task

    @app.get("/tasks/{task_id}/log", response_class=PlainTextResponse)
    def task_log(task_id: str, lines: int = 200):
        try:
            text = read_tail(task_id, lines)
        except ValueError:
            raise HTTPException(400, "invalid task id") from None
        if text is None:
            raise HTTPException(404, "no log for this task")
        return text

    @app.post("/tasks/{task_id}/cancel")
    def stop_task(task_id: str, body: StopRequest):
        with lock:
            settle_orphans()
            _require(task_id)
            row = repo.get_task(conn, task_id)
            if row["status"] in ("stopping", "cancelled"):
                if body.by == "user" and row["status"] == "stopping":  # the user's decision counts more
                    conn.execute("UPDATE tasks SET delegation=json_remove(delegation,'$.cancelled_by') WHERE id=?",
                                 (task_id,))
                return {"status": row["status"]}
            if not row["delegation"] or row["status"] != "in_progress":
                raise HTTPException(409, "No active cancellable delegation")
            conn.execute("UPDATE tasks SET status='stopping',stop_reason=?,updated_at=? WHERE id=?",
                         (body.reason.strip(), repo.ts(clock()), task_id))
            if body.by == "agent":
                conn.execute("UPDATE tasks SET delegation=json_set(delegation,'$.cancelled_by','agent') WHERE id=?",
                             (task_id,))
            stop_asked[task_id] = time.monotonic()
            return {"status": "stopping"}

    def save_progress(task_id, body):
        _require(task_id)
        row = repo.get_task(conn, task_id)
        if row["status"] == "cancelled" or (row["delegation"] and row["status"] not in
                                            ("in_progress", "stopping")):
            raise HTTPException(409, "Delegation already finished")
        if row["delegation"] and body and body.metadata:
            meta = json.loads(row["delegation"])
            for key in ("workspace", "tokens", "observed_cost", "confirmed_model",
                        "confirmed_effort", "session_id", "partial_changes_preserved",
                        "message_count", "tool_count", "cost_partial"):
                if key in body.metadata:
                    meta[key] = body.metadata[key]
            conn.execute("UPDATE tasks SET delegation=? WHERE id=?", (json.dumps(meta), task_id))
        return row

    @app.post("/tasks/{task_id}/progress")
    def progress(task_id: str, body: Progress):
        with lock:
            row = repo.get_task(conn, task_id)
            if row and row["status"] == "cancelled":  # given up as orphaned, but the worker is back
                return {"status": "stopping", "reason": row["stop_reason"], "cancelled_by": stopped_by(row)}
            row = save_progress(task_id, body)
            last_report[task_id] = time.monotonic()
            return {"status": row["status"], "reason": row["stop_reason"], "cancelled_by": stopped_by(row)}

    def stopped_by(row) -> str:
        return json.loads(row["delegation"] or "{}").get("cancelled_by", "user")

    def record_stop(row):
        last_report.pop(row["id"], None)
        stop_asked.pop(row["id"], None)
        conn.execute("UPDATE tasks SET status='cancelled',updated_at=?,"
                     "delegation=json_set(delegation,'$.partial_changes_preserved',json('true')) WHERE id=?",
                     (repo.ts(clock()), row["id"]))
        by = stopped_by(repo.get_task(conn, row["id"]))
        return {"status": "cancelled", "reason": row["stop_reason"], "cancelled_by": by,
                "retry_allowed": by == "agent", "partial_changes_preserved": True}

    @app.post("/tasks/{task_id}/cancelled")
    def stopped(task_id: str, body: Progress):
        with lock:
            if not (row := repo.get_task(conn, task_id)) or row["status"] != "stopping":
                raise HTTPException(409, "No stop requested")
            save_progress(task_id, body)
            return record_stop(row)

    @app.post("/tasks/{task_id}/complete")
    def complete(task_id: str, body: CompleteIn | None = None):
        with lock:
            row = save_progress(task_id, body)
            if row["status"] == "stopping":
                return record_stop(row)
            repo.complete_task(conn, task_id, body.result if body else None)
        return {"status": "done"}

    @app.post("/tasks/{task_id}/fail")
    def fail(task_id: str, body: FailIn):
        with lock:
            row = save_progress(task_id, body)
            if row["status"] == "stopping" and not body.stop_failed:
                return record_stop(row)
            if row["delegation"]:
                conn.execute("UPDATE tasks SET status='failed',error=?,updated_at=? WHERE id=?",
                             (body.error, repo.ts(clock()), task_id))
                return {"status": "failed"}
            return {"status": repo.fail_task(conn, task_id, body.error)}

    @app.post("/incidents", status_code=201)
    def incident(body: IncidentIn):
        with lock:
            return {"id": repo.add_incident(conn, body.agent, body.kind, body.detail)}

    @app.get("/incidents")
    def incidents():
        with lock:
            return [dict(r) for r in repo.list_incidents(conn)]

    @app.post("/usage")
    def usage(body: UsageIn):
        with lock:
            repo.report_usage(conn, body.agent, body.pct_used, body.window_started_at,
                              body.weekly_pct_used, body.weekly_resets_at, now=clock().timestamp())
        return {"ok": True}

    @app.put("/agents/{agent}/capabilities")
    def capabilities(agent: str, body: CapabilitiesIn):
        with lock:
            repo.set_capabilities(conn, agent, body.capabilities)
        return {"ok": True}

    # --- issue coordination API --------------------------------------------------------

    def _root() -> str:
        return os.environ.get("A2A_LINK_HOME") or str(Path.home() / ".a2a_link")

    @app.post("/profiles/resolve")
    def profiles_resolve(body: ProfileResolveIn):
        """user override > task type profile > executor default; 422 instead of a silent fallback."""
        override = body.user_override.model_dump() if body.user_override else None
        try:
            profile, source = resolve_profile(body.agent, body.task_type, override)
        except ProfileError as e:
            return JSONResponse({"error": e.code, "detail": e.detail}, status_code=422)
        return {"requested_profile": profile, "source": source}

    @app.post("/issues")
    def issues_create(body: IssueIn):
        return run(lambda c, now, lease: repo.create_issue(c, now, _root(), body.model_dump()))

    @app.get("/issues/{issue_id}")
    def issues_get(issue_id: str):
        return run(lambda c, now, lease: (200, repo.issue_snapshot(c, issue_id)))

    @app.put("/issues/{issue_id}/participants/{key}/handle")
    def issues_handle(issue_id: str, key: str, body: HandlePutIn):
        return run(lambda c, now, lease: repo.save_handle(c, now, issue_id, key, body.model_dump()))

    @app.post("/issues/{issue_id}/participants/{key}/generation")
    def issues_generation(issue_id: str, key: str, body: GenerationIn):
        return run(lambda c, now, lease: repo.bump_generation(c, now, issue_id, key, body.model_dump()))

    @app.post("/issues/{issue_id}/participants/{key}/messages")
    def issues_message(issue_id: str, key: str, body: MessageIn):
        return run(lambda c, now, lease: repo.reserve_message(c, now, lease, issue_id, key,
                                                              body.model_dump()))

    @app.get("/issues/{issue_id}/participants/{key}/messages")
    def issues_messages(issue_id: str, key: str):
        return run(lambda c, now, lease: repo.list_messages(c, issue_id, key))

    @app.post("/issues/{issue_id}/participants/{key}/ready")
    def issues_ready(issue_id: str, key: str, body: ReadyIn):
        return run(lambda c, now, lease: repo.mark_ready(c, now, issue_id, key, body.model_dump()))

    @app.post("/issues/{issue_id}/attempts/{attempt_id}/process")
    def attempts_process(issue_id: str, attempt_id: str, body: ProcessIn):
        return run(lambda c, now, lease: repo.attempt_process(c, now, issue_id, attempt_id,
                                                              body.model_dump()))

    @app.post("/issues/{issue_id}/attempts/{attempt_id}/heartbeat")
    def attempts_heartbeat(issue_id: str, attempt_id: str, body: OwnerIn):
        return run(lambda c, now, lease: repo.attempt_heartbeat(c, now, lease, issue_id, attempt_id,
                                                                body.model_dump()))

    @app.post("/issues/{issue_id}/attempts/{attempt_id}/termination_confirmed")
    def attempts_termination(issue_id: str, attempt_id: str, body: TerminationIn):
        return run(lambda c, now, lease: repo.attempt_termination(c, now, issue_id, attempt_id,
                                                                  body.model_dump()))

    @app.post("/issues/{issue_id}/attempts/{attempt_id}/result")
    def attempts_result(issue_id: str, attempt_id: str, body: ResultIn):
        return run(lambda c, now, lease: repo.attempt_result(c, now, issue_id, attempt_id,
                                                             body.model_dump()))

    @app.post("/issues/{issue_id}/messages/{message_id}/retry")
    def messages_retry(issue_id: str, message_id: str, body: RetryIn):
        return run(lambda c, now, lease: repo.retry_message(c, now, lease, issue_id, message_id,
                                                            body.model_dump()))

    @app.post("/issues/{issue_id}/messages/{message_id}/abandon")
    def messages_abandon(issue_id: str, message_id: str, body: AbandonIn):
        return run(lambda c, now, lease: repo.abandon_message(c, now, issue_id, message_id,
                                                              body.model_dump()))

    @app.post("/issues/{issue_id}/proposals")
    def proposals_create(issue_id: str, body: ProposalIn):
        return run(lambda c, now, lease: repo.create_proposal(c, now, issue_id, body.model_dump()))

    @app.post("/issues/{issue_id}/proposals/{proposal_id}/revisions")
    def proposals_revise(issue_id: str, proposal_id: str, body: RevisionIn):
        return run(lambda c, now, lease: repo.revise_proposal(c, now, issue_id, proposal_id,
                                                              body.model_dump()))

    @app.post("/issues/{issue_id}/decisions")
    def decisions_create(issue_id: str, body: DecisionIn):
        return run(lambda c, now, lease: repo.decide(c, now, issue_id, body.model_dump()))

    @app.post("/issues/{issue_id}/integrations")
    def integrations_start(issue_id: str, body: IntegrationIn):
        return run(lambda c, now, lease: repo.start_integration(c, now, lease, issue_id,
                                                                body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/process")
    def integrations_process(issue_id: str, integration_id: str, body: ProcessIn):
        return run(lambda c, now, lease: repo.integration_process(c, now, issue_id, integration_id,
                                                                  body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/heartbeat")
    def integrations_heartbeat(issue_id: str, integration_id: str, body: OwnerIn):
        return run(lambda c, now, lease: repo.integration_heartbeat(c, now, lease, issue_id,
                                                                    integration_id, body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/termination_confirmed")
    def integrations_termination(issue_id: str, integration_id: str, body: TerminationIn):
        return run(lambda c, now, lease: repo.integration_termination(c, now, issue_id,
                                                                      integration_id, body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/takeover")
    def integrations_takeover(issue_id: str, integration_id: str, body: TakeoverIn):
        return run(lambda c, now, lease: repo.integration_takeover(c, now, lease, issue_id,
                                                                   integration_id, body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/candidate")
    def integrations_candidate(issue_id: str, integration_id: str, body: CandidateIn):
        return run(lambda c, now, lease: repo.integration_candidate(c, now, issue_id, integration_id,
                                                                    body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/tests")
    def integrations_tests(issue_id: str, integration_id: str, body: TestsIn):
        return run(lambda c, now, lease: repo.integration_tests(c, now, issue_id, integration_id,
                                                                body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/advance")
    def integrations_advance(issue_id: str, integration_id: str, body: AdvanceIn):
        return run(lambda c, now, lease: repo.integration_advance(c, now, issue_id, integration_id,
                                                                  body.model_dump()))

    @app.post("/issues/{issue_id}/integrations/{integration_id}/result")
    def integrations_result(issue_id: str, integration_id: str, body: IntegrationResultIn):
        return run(lambda c, now, lease: repo.integration_result(c, now, issue_id, integration_id,
                                                                 body.model_dump()))

    @app.post("/issues/{issue_id}/close")
    def issues_close(issue_id: str, body: CloseIn):
        return run(lambda c, now, lease: repo.close_issue(c, now, issue_id, body.model_dump()))

    # --- background test jobs ----------------------------------------------------------
    register_test_job_routes(app, db_path, store=test_job_store)

    register_user_commands(app, desk)
    register_test_approvals(app)

    @app.post("/shutdown", status_code=202)
    def shutdown():
        """Stop this server. The database and logs stay; unfinished work is not cancelled."""
        if app.state.server is None:
            raise HTTPException(409, "This server can only be stopped where it was started.")
        app.state.server.should_exit = True
        if app.state.owns_process:  # a hung request or thread must not keep it alive
            timer = threading.Timer(8, os._exit, [0])
            timer.daemon = True
            timer.start()
        return {"status": "stopping"}

    @app.get("/events")
    async def events(once: bool = False):
        async def gen():
            while not getattr(app.state.server, "should_exit", False):
                yield f"data: {json.dumps(snapshot())}\n\n"
                if once:
                    return
                await asyncio.sleep(2)

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def _default_app() -> FastAPI:
    return create_app(settings.database())


if __name__ == "__main__":
    from balancer.serving import local_server

    main_app = _default_app()
    main_app.state.owns_process = True
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    server = local_server(main_app, host="127.0.0.1", port=port)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise SystemExit(3)

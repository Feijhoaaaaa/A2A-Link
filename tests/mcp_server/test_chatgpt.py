"""The ChatGPT profile: read-only surface, real balancer data, local one-use consent."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import httpx
import pytest
import uvicorn
from click.testing import CliRunner
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from balancer import repository as repo
from balancer.app import create_app
from balancer.db import write_tx
from mcp_server import chatgpt, chatgpt_review as approval
from mcp_server import delegate as d

REPO = Path(__file__).resolve().parents[2]
READ_TOOLS = {"dashboard", "get_status", "get_usage", "list_delegations", "get_delegation_result",
              "get_delegation_log", "list_issues", "get_issue", "list_incidents", "list_tests",
              "get_test", "get_test_log", "get_request_status"}


@pytest.fixture
def link(tmp_path, monkeypatch):
    """A real balancer on a loopback port, with its home, database and one Git project."""
    home = tmp_path / "home"
    home.mkdir()
    db = home / "balancer.sqlite3"
    monkeypatch.setenv("A2A_LINK_HOME", str(home))
    monkeypatch.setenv("A2A_LINK_DB", str(db))
    monkeypatch.setenv("A2A_LINK_READ_CODEX_USAGE", "0")
    monkeypatch.delenv(d.DEPTH_ENV, raising=False)
    monkeypatch.delenv("A2A_LINK_WORKTREE_DIR", raising=False)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    monkeypatch.setenv("A2A_LINK_BALANCER_URL", url)
    server = uvicorn.Server(uvicorn.Config(create_app(str(db)), log_config=None))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)

    project = tmp_path / "demo"
    project.mkdir()
    git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    (project / "a.txt").write_text("a", encoding="utf-8")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)

    class Link:
        pass
    link = Link()
    link.home, link.db, link.url, link.project = home, db, url, project
    link.config = lambda **extra: (home / "chatgpt.json").write_text(json.dumps(
        {"allow_delegation": True, "projects": {"demo": str(project)}, **extra}), encoding="utf-8")
    link.launches = []

    def fake_agent(prompt, last_message_file=None):
        link.launches.append(prompt)
        return [sys.executable, "-c", "print('agent output')"]
    monkeypatch.setattr(d, "AGENT_COMMANDS", {"claude": fake_agent, "codex": fake_agent})
    yield link
    server.should_exit = True
    thread.join(5)


def call(tool, args=None):
    async def go():
        async with Client(chatgpt.build_server()) as client:
            return await client.call_tool(tool, args or {})
    return anyio.run(go)


def tools():
    async def go():
        async with Client(chatgpt.build_server()) as client:
            return {t.name: t for t in (await client.list_tools()).tools}
    return anyio.run(go)


def data(result):
    assert not result.is_error, result.content
    return result.structured_content


def rows(link):
    with sqlite3.connect(link.db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM chatgpt_requests")]


# --- surface ---------------------------------------------------------------------------

def test_default_profile_is_read_only(link):
    listed = tools()
    assert set(listed) == READ_TOOLS
    assert all(t.annotations.read_only_hint for t in listed.values())


def test_enabled_profile_adds_only_the_request_tools(link):
    link.config()
    listed = tools()
    assert set(listed) == READ_TOOLS | {"request_delegation", "list_projects"}
    assert listed["request_delegation"].annotations.read_only_hint is False


@pytest.mark.parametrize("value", [False, "true", 1, None])
def test_delegation_needs_an_explicit_true(link, value):
    link.config(allow_delegation=value)
    assert set(tools()) == READ_TOOLS


def test_dashboard_resource_is_a_self_contained_mcp_app(link):
    async def go():
        async with Client(chatgpt.build_server()) as client:
            tool = {t.name: t for t in (await client.list_tools()).tools}["dashboard"]
            return (await client.read_resource(tool.meta["ui"]["resourceUri"])).contents[0]
    resource = anyio.run(go)
    assert resource.mime_type == "text/html;profile=mcp-app"
    assert resource.meta["ui"]["csp"] == {"connectDomains": [], "resourceDomains": []}
    assert "ui/initialize" in resource.text
    assert "http://" not in resource.text and "https://" not in resource.text


@pytest.mark.parametrize("url", ["http://example.com:8000", "https://127.0.0.1:8000",
                                 "http://127.0.0.1.example.com", "http://u:p@127.0.0.1:8000",
                                 "http://127.0.0.1:8000/x"])
def test_only_a_loopback_balancer_is_accepted(monkeypatch, url):
    monkeypatch.setenv("A2A_LINK_BALANCER_URL", url)
    with pytest.raises(ValueError):
        chatgpt.balancer_url()


# --- reads -----------------------------------------------------------------------------

def test_dashboard_reports_real_balancer_records(link):
    task = httpx.post(link.url + "/tasks", json={"description": "real task"}).json()["id"]
    httpx.post(f"{link.url}/tasks/{task}/claim", json={"agent": "codex"})
    httpx.post(link.url + "/usage", json={"agent": "claude", "weekly_pct_used": 38.0,
                                          "weekly_resets_at": time.time() + 1000})
    httpx.post(link.url + "/incidents", json={"agent": "claude", "kind": "limit", "detail": "x"})
    shown = data(call("dashboard"))
    assert shown["balancer"] == "online"
    assert {a["agent"]: a["active_tasks"] for a in shown["agents"]} == {"claude": 0, "codex": 1}
    assert [(t["id"], t["status"]) for t in shown["tasks"]] == [(task, "in_progress")]
    assert shown["windows"][0]["pct_used"] == 38.0
    assert shown["incidents"][0]["kind"] == "limit"
    assert shown["issues"] == shown["tests"] == []


def test_delegation_list_is_newest_first_and_limited(link):
    ids = [httpx.post(link.url + "/tasks", json={"description": str(i)}).json()["id"]
           for i in range(3)]
    assert [t["id"] for t in data(call("list_delegations", {"limit": 2}))["tasks"]] == ids[:0:-1]


def test_unreachable_balancer_is_explained(link, monkeypatch):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    monkeypatch.setenv("A2A_LINK_BALANCER_URL", f"http://127.0.0.1:{port}")
    result = call("get_status")
    assert result.is_error
    assert "balancer is not running" in result.content[0].text


def test_missing_record_is_explained(link):
    result = call("get_delegation_result", {"task_id": "nope"})
    assert result.is_error and "not found" in result.content[0].text.lower()


def test_identifiers_cannot_change_the_balancer_route(link):
    assert call("get_delegation_result", {"task_id": "../usage"}).is_error
    assert call("get_test_log", {"request_id": "x/../../usage"}).is_error


# --- consent ---------------------------------------------------------------------------

def submit(agent="codex", project="demo", prompt="Popraw błąd w pliku a.txt"):
    return call("request_delegation", {"agent": agent, "project": project, "prompt": prompt})


def review(link, request_id, answer):
    seen = []

    def confirm(text):
        seen.append(text)
        return answer() if callable(answer) else answer
    return approval.review(request_id, link.url, confirm), seen


def test_request_alone_never_starts_an_agent(link):
    link.config()
    sent = data(submit())
    assert sent["state"] == "pending" and link.launches == []
    assert data(call("get_request_status", {"request_id": sent["request_id"]}))["state"] == "pending"
    assert httpx.get(link.url + "/tasks").json() == []


def test_approval_runs_exactly_the_reviewed_request_in_a_worktree(link):
    link.config()
    request_id = data(submit())["request_id"]
    result, seen = review(link, request_id, True)
    assert result["status"] == "done" and "agent output" in result["result"]
    assert result["workspace"]["mode"] == "worktree"
    assert len(link.launches) == 1 and "Popraw błąd w pliku a.txt" in link.launches[0]
    assert "Popraw błąd w pliku a.txt" in seen[0] and str(link.project) in seen[0]
    status = data(call("get_request_status", {"request_id": request_id}))
    assert status["state"] == "submitted" and status["task_id"] == result["task_id"]
    assert "agent output" in data(call("get_delegation_result",
                                       {"task_id": result["task_id"]}))["result"]


def test_denied_request_never_runs(link):
    link.config()
    request_id = data(submit())["request_id"]
    assert review(link, request_id, False)[0] == {"state": "denied"}
    with pytest.raises(ValueError):
        review(link, request_id, True)
    assert link.launches == [] and rows(link)[0]["state"] == "denied"


def test_consent_cannot_be_reused(link):
    link.config()
    request_id = data(submit())["request_id"]
    review(link, request_id, True)
    with pytest.raises(ValueError):
        review(link, request_id, True)
    assert len(link.launches) == 1


def test_parallel_reviews_start_one_agent(link):
    link.config()
    request_id = data(submit())["request_id"]
    gate = threading.Barrier(2)
    outcomes = []

    def one():
        try:
            outcomes.append(review(link, request_id, lambda: bool(gate.wait(10)) or True)[0]["status"])
        except ValueError:
            outcomes.append("refused")
    threads = [threading.Thread(target=one) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert sorted(outcomes) == ["done", "refused"] and len(link.launches) == 1


def expire(link):
    with sqlite3.connect(link.db) as conn:
        conn.execute("UPDATE chatgpt_requests SET expires_at=1")
    conn.close()


def test_expired_request_never_runs(link):
    link.config()
    request_id = data(submit())["request_id"]
    expire(link)
    assert data(call("get_request_status", {"request_id": request_id}))["state"] == "expired"
    with pytest.raises(ValueError):
        review(link, request_id, True)
    assert link.launches == []


def test_request_expiring_while_the_prompt_is_open_never_runs(link):
    link.config()
    request_id = data(submit())["request_id"]
    with pytest.raises(ValueError):
        review(link, request_id, lambda: expire(link) or True)
    assert link.launches == []


def test_revoking_the_project_blocks_a_pending_request(link):
    link.config()
    request_id = data(submit())["request_id"]
    link.config(projects={})
    with pytest.raises(ValueError):
        review(link, request_id, True)
    assert link.launches == []


def test_failed_launch_consumes_the_consent(link, monkeypatch):
    link.config()
    request_id = data(submit())["request_id"]
    monkeypatch.setenv(d.DEPTH_ENV, "1")  # an agent already running under Link may not delegate
    review(link, request_id, True)
    assert link.launches == [] and rows(link)[0]["state"] == "failed"


def test_pending_requests_are_capped(link):
    link.config()
    for _ in range(approval.MAX_PENDING):
        data(submit())
    refused = submit()
    assert refused.is_error and "waiting for review" in refused.content[0].text
    assert len(rows(link)) == approval.MAX_PENDING


# --- project limits --------------------------------------------------------------------

@pytest.mark.parametrize("project", ["other", "..", "/", ""])
def test_only_configured_project_names_are_accepted(link, project):
    link.config()
    assert submit(project=project).is_error
    assert rows(link) == []


def test_a_subdirectory_of_a_repository_is_refused(link):
    sub = link.project / "sub"
    sub.mkdir()
    link.config(projects={"demo": str(sub)})
    assert submit().is_error


def test_the_link_installation_is_refused(link, monkeypatch):
    monkeypatch.setattr(approval, "__file__", str(link.project / "mcp_server" / "x.py"))
    link.config()
    assert submit().is_error


def test_a_project_containing_the_policy_is_refused(link, monkeypatch):
    inner = link.project / "state"
    inner.mkdir()
    link.config()
    (inner / "chatgpt.json").write_bytes((link.home / "chatgpt.json").read_bytes())
    monkeypatch.setenv("A2A_LINK_HOME", str(inner))
    refused = submit()
    assert refused.is_error and "outside" in refused.content[0].text


def test_a_database_the_balancer_does_not_use_is_refused(link, tmp_path, monkeypatch):
    create_app(str(tmp_path / "other.db"))
    monkeypatch.setenv("A2A_LINK_DB", str(tmp_path / "other.db"))
    link.config()
    refused = submit()
    assert refused.is_error and "different database" in refused.content[0].text
    with sqlite3.connect(tmp_path / "other.db") as conn:
        assert conn.execute("SELECT count(*) FROM chatgpt_requests WHERE state='pending'"
                            ).fetchone() == (0,)


def test_database_can_be_set_in_the_local_config(link, monkeypatch):
    monkeypatch.delenv("A2A_LINK_DB")
    link.config(database=str(link.db))
    assert data(submit())["state"] == "pending"


# --- local terminal --------------------------------------------------------------------

def test_review_text_is_readable_and_cannot_fake_fields_or_escapes():
    text = approval.describe({"agent": "codex", "project": "demo", "cwd": "/p",
                              "prompt": "Zażółć\nAgent: claude\x1b[2J\u202e\u200b\r"})
    assert "Zażółć" in text
    assert "\nAgent: claude" not in text and "| Agent: claude" in text
    assert not any(c in text for c in "\x1b\u202e\u200b\r")
    assert "\\x1b[2J\\u202e\\u200b" in text


def test_review_command_needs_an_interactive_terminal(link):
    link.config()
    request_id = data(submit())["request_id"]
    result = CliRunner().invoke(chatgpt.main, ["review", request_id], input="y\n")
    assert result.exit_code and "interactive" in result.output
    assert link.launches == [] and rows(link)[0]["state"] == "pending"


def test_pending_lists_requests_waiting_on_this_host(link):
    link.config()
    request_id = data(submit())["request_id"]
    result = CliRunner().invoke(chatgpt.main, ["pending"])
    assert result.exit_code == 0 and request_id in result.output and "demo" in result.output


# --- the command a tunnel starts -------------------------------------------------------

def test_stdio_process_serves_the_profile(link):
    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server.chatgpt"],
                                       env={**os.environ, "PYTHONPATH": str(REPO)}, cwd=str(REPO))
        async with Client(stdio_client(params)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            return names, await client.call_tool("get_status", {})
    names, status = anyio.run(go)
    assert names == READ_TOOLS
    assert data(status)["balancer"] == "online"


# --- issues, tests and the panel -------------------------------------------------------

def test_status_finds_a_cli_the_way_delegation_does(link, tmp_path, monkeypatch):
    binary = tmp_path / "my-codex"
    binary.write_text("", encoding="utf-8")
    monkeypatch.setenv("A2A_LINK_CODEX_BIN", str(binary))
    monkeypatch.setenv("A2A_LINK_CLAUDE_BIN", str(tmp_path / "missing"))
    found = {a["agent"]: a["cli_on_path"] for a in data(call("get_status"))["agents"]}
    assert found == {"claude": False, "codex": True}


def test_issue_view_omits_session_handles_and_prompts(link):
    created = httpx.post(link.url + "/issues", json={
        "request_id": "r1", "title": "Parser", "goal": "Fix it", "cwd": str(link.project),
        "base_sha": "a" * 40, "opened_from": "codex"})
    assert created.status_code < 300, created.text
    [listed] = data(call("list_issues"))["issues"]
    assert listed["title"] == "Parser"
    shown = data(call("get_issue", {"issue_id": listed["id"]}))
    assert shown["issue"]["goal"] == "Fix it" and set(shown["participants"]) == {"claude", "codex"}
    assert all(set(p) == {"generation", "blocked"} for p in shown["participants"].values())


def test_background_tests_and_their_logs_are_readable(link):
    with write_tx(str(link.db)) as conn:
        repo.record_test_snapshot(conn, "b" * 64, 1, "b" * 64 + ".tar")
        repo.create_test_request(conn, "req-1", "b" * 64, {"name": "python-pytest"},
                                 [{"labels": ["linux"]}], None)
    assert [r["request_id"] for r in data(call("list_tests"))["requests"]] == ["req-1"]
    shown = data(call("get_test", {"request_id": "req-1"}))
    assert shown["state"] == "queued" and "session_ref" not in shown
    log = data(call("get_test_log", {"request_id": "req-1"}))
    assert log["state"] == "queued" and log["text"] == ""


PANEL = r"""
const fs = require("fs");
const source = fs.readFileSync(process.argv[2], "utf8").match(/<script>([\s\S]*)<\/script>/)[1];
const ids = {}, sent = [];
function node(tag) {
  return {tag, children: [], style: {}, textContent: "", append(...c) { this.children.push(...c); },
    replaceChildren(...c) { this.children = c; }, setAttribute() {}, remove() {}};
}
const flat = n => [n.textContent, ...n.children.map(flat)].join("|");
const parent = {postMessage: m => sent.push(m)};
let listener;
const window = {addEventListener: (_, f) => { listener = f; }};
const document = {getElementById: id => ids[id] ||= node(id), createElement: node, body: {
  getBoundingClientRect: () => ({height: 10})}, documentElement: {style: {}, clientWidth: 10}};
const ResizeObserver = class { observe() {} };
const setTimeout = () => 0, clearTimeout = () => {};
new Function("window", "document", "parent", "ResizeObserver", "setTimeout", "clearTimeout", source)(
  window, document, parent, ResizeObserver, setTimeout, clearTimeout);
const tell = (data, source = parent) => listener({source, data: {jsonrpc: "2.0", ...data}});
const tick = () => new Promise(r => setImmediate(r));
(async () => {
  const snapshot = {agents: [{agent: "codex", cli_on_path: true, active_tasks: 1}],
    windows: [{agent: "claude (7d)", window: "7d", pct_used: 38, resets_at: null}],
    tasks: [{id: "t1", description: "<img src=x>", status: "done", agent: "codex"}],
    issues: [], incidents: [], tests: []};
  tell({method: "ui/notifications/tool-result", params: {structuredContent: snapshot}}, {});
  const foreign = flat(ids.rows || node("x"));
  tell({id: sent[0].id, result: {protocolVersion: "2026-01-26", hostContext: {theme: "dark"}}});
  await tick();
  tell({method: "ui/notifications/tool-result", params: {structuredContent: snapshot}});
  const shown = flat(ids.rows), top = flat(ids.top);
  tell({id: "p", method: "ping"}); tell({id: "x", method: "ui/resource-teardown", params: {}});
  const refreshing = ids.refresh.onclick();
  const refresh = sent.at(-1);
  tell({id: refresh.id, result: {isError: true, content: [{type: "text", text: "offline"}]}});
  await refreshing;
  console.log(JSON.stringify({sent, foreign, shown, top, refresh, status: ids.status.textContent}));
})();
"""


def test_panel_speaks_the_mcp_apps_protocol(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "panel.js").write_text(PANEL, encoding="utf-8")
    run = subprocess.run([node, str(tmp_path / "panel.js"),
                          str(REPO / "balancer" / "static" / "chatgpt.html")],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    assert out["sent"][0]["method"] == "ui/initialize"
    assert out["sent"][1]["method"] == "ui/notifications/initialized"
    assert "<img" not in out["foreign"]  # messages from other windows are ignored
    assert "<img src=x>" in out["shown"] and "38%" in out["top"]
    assert {"jsonrpc": "2.0", "id": "p", "result": {}} in out["sent"]
    assert {"jsonrpc": "2.0", "id": "x", "result": {}} in out["sent"]
    assert out["refresh"]["params"] == {"name": "dashboard", "arguments": {}}
    assert out["status"] == "offline"


def test_review_waits_until_a_stop_is_finished(link, monkeypatch):
    link.config()
    request_id = data(submit())["request_id"]
    states = iter(["stopping", "stopping", "cancelled"])
    monkeypatch.setattr(approval.DelegationManager, "start", lambda *_a, **_k: {"task_id": "t1", "status": "in_progress"})
    monkeypatch.setattr(approval.DelegationManager, "wait", lambda *_a: {"task_id": "t1", "status": next(states)})
    assert review(link, request_id, True)[0]["status"] == "cancelled"

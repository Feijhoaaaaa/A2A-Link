import contextlib
import threading

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import mcp_server.delegate as d
from balancer.app import create_app
from balancer.db import get_connection, init_schema


@pytest.fixture
def balancer(tmp_path, monkeypatch):
    """Real balancer app served in-process; httpx.Client in delegate.py is pointed at it."""
    client = TestClient(create_app(str(tmp_path / "b.db")))
    monkeypatch.setattr(d.DelegationManager, "_client", lambda self: contextlib.nullcontext(client))
    monkeypatch.delenv(d.DEPTH_ENV, raising=False)
    return client


def _fake_cli(monkeypatch, gate=None, code=0, out="done!", err=""):
    seen = {}

    def fake(command, cwd, timeout_s, env, **progress):
        seen.update(command=command, cwd=cwd, env=env, timeout_s=timeout_s)
        if gate is not None:
            gate.wait(10)
        return code, out, err

    monkeypatch.setattr(d, "run_cli_task", fake)
    return seen


def test_fast_task_completes_and_result_is_stored(balancer, monkeypatch, tmp_path):
    _fake_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    started = mgr.start("codex", "do it", str(tmp_path))
    res = mgr.wait(started["task_id"], 10)
    assert res["status"] == "done" and res["result"] == "done!"
    stored = balancer.get(f"/tasks/{started['task_id']}").json()
    assert stored["status"] == "done" and stored["result"] == "done!"


def test_the_time_limit_can_be_set_for_one_task(balancer, monkeypatch, tmp_path):
    seen = _fake_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    for asked, used in ((1800, 1800), (None, 600)):
        mgr.wait(mgr.start("codex", "x", str(tmp_path), asked)["task_id"], 10)
        assert seen["timeout_s"] == used
    for wrong in (0, 59, 7201, True):
        assert mgr.start("codex", "x", str(tmp_path), wrong)["status"] == "refused"


def _interrupted(monkeypatch, mgr, cwd, agent, lines, code=1):
    def fake(command, **kw):
        fake.command = command
        for line in lines:
            kw["on_line"]("stdout", line)
        return code, "ok" if code == 0 else "", "timed out after 600s"
    monkeypatch.setattr(d, "run_cli_task", fake)
    return fake


def test_a_delegation_continues_in_the_same_session_and_branch(balancer, monkeypatch, tmp_path):
    import subprocess
    monkeypatch.setenv("A2A_LINK_WORKTREE_DIR", str(tmp_path / "wt"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init"], ["-c", "user.name=t", "-c", "user.email=t@example.test", "commit",
                            "--allow-empty", "-m", "x"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    mgr = d.DelegationManager("http://x")
    fake = _interrupted(monkeypatch, mgr, repo, "codex", ['{"type":"thread.started","thread_id":"abc-1"}'])
    first = mgr.wait(mgr.start("codex", "big job", str(repo), title="Big")["task_id"], 10)
    assert first["status"] == "failed" and "continue_delegation" in first["hint"]
    other = d.DelegationManager("http://x")  # the chat was restarted
    again = other.wait(other.resume(first["task_id"])["task_id"], 10)
    assert fake.command[:3] == ["codex", "exec", "resume"] and fake.command[-2] == "abc-1"
    assert "-s" not in fake.command and 'sandbox_mode="workspace-write"' in fake.command
    assert "timed out after 600s" in fake.command[-1]
    assert again["workspace"]["branch"] == first["workspace"]["branch"]
    assert (again["continues"], again["title"], again["model"]) == (first["task_id"], "Big", first["model"])
    subprocess.run(["git", "worktree", "remove", "--force", first["workspace"]["path"]], cwd=repo, check=True)
    assert "gone" in other.resume(first["task_id"])["error"]


def test_unsaved_changes_are_reported(monkeypatch, tmp_path):
    import mcp_server.worktree as w
    monkeypatch.setattr(w, "git", lambda args, cwd: (128, "", "Permission denied") if args[0] == "add" else (0, "", ""))
    workspace = w.Workspace("worktree", str(tmp_path), repo="r", path=str(tmp_path), branch="b", base="c")
    w.finalize(workspace, "done")
    assert "NOT SAVED" in workspace.view()["warnings"][0]


def test_what_cannot_be_continued(balancer, monkeypatch, tmp_path):
    mgr = d.DelegationManager("http://x")
    _fake_cli(monkeypatch)
    plain = mgr.start("codex", "x", str(tmp_path))["task_id"]
    mgr.wait(plain, 10)
    assert "no saved session" in mgr.resume(plain)["error"]
    assert mgr.resume("missing")["status"] == "refused"
    init = '{"type":"system","subtype":"init","session_id":"abc"}'
    for by, allowed in (("user", False), ("agent", True)):
        def fake(command, **kw):
            kw["on_line"]("stdout", init)
            balancer.post(f"/tasks/{balancer.get('/tasks').json()[-1]['id']}/cancel", json={"by": by, "reason": "r"})
            assert kw["stop_requested"]()
            raise d.ProcessCancelled
        monkeypatch.setattr(d, "run_cli_task", fake)
        out = mgr.wait(mgr.start("claude", "x", str(tmp_path))["task_id"], 10)
        assert (out["status"], out["cancelled_by"], out["retry_allowed"]) == ("cancelled", by, allowed)
        fake = _interrupted(monkeypatch, mgr, tmp_path, "claude", [init], 0)
        again = mgr.resume(out["task_id"])
        assert (again["status"] != "refused") is allowed
    mgr.wait(again["task_id"], 10)
    assert "--resume" in fake.command


def test_an_agent_cancels_only_its_own_delegation(balancer, monkeypatch, tmp_path):
    import sys
    monkeypatch.setitem(d.AGENT_COMMANDS, "codex", lambda *args: [
        sys.executable, "-c", "import time;time.sleep(30)", "prompt"])
    mgr = d.DelegationManager("http://x")
    task = mgr.start("codex", "x", str(tmp_path))["task_id"]
    assert d.DelegationManager("http://x").cancel(task)["status"] == "refused"
    out = mgr.cancel(task, "not needed")
    assert (out["status"], out["cancelled_by"], out["reason"]) == ("cancelled", "agent", "not needed")


def test_an_interrupted_run_still_has_a_cost(balancer, monkeypatch, tmp_path):
    import json
    mgr = d.DelegationManager("http://x")
    def message(key, n):
        return json.dumps({"type": "assistant", "message": {"id": key, "content": [], "usage": {
            "input_tokens": n, "cache_read_input_tokens": 100, "output_tokens": 10}}})
    _interrupted(monkeypatch, mgr, tmp_path, "claude", [message("a", 1), message("a", 5), message("b", 5)])
    out = mgr.wait(mgr.start("claude", "x", str(tmp_path))["task_id"], 10)
    assert out["cost_partial"] and out["observed_cost"] > 0
    assert (out["tokens"]["input"], out["tokens"]["output"]) == (210, 20)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    folder = tmp_path / "codex" / "sessions" / "2026"
    folder.mkdir(parents=True)
    def spent(n):
        with (folder / "rollout-abc-1.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"payload": {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": n, "cached_input_tokens": 0, "output_tokens": n}}}}) + "\n")
    def fake(command, **kw):
        kw["on_line"]("stdout", '{"type":"thread.started","thread_id":"abc-1"}')
        spent(1000 if "resume" not in command else 1500)
        return 1, "", "timed out"
    monkeypatch.setattr(d, "run_cli_task", fake)
    first = mgr.wait(mgr.start("codex", "x", str(tmp_path))["task_id"], 10)
    assert first["tokens"]["input"] == 1000 and first["observed_cost"] > 0
    second = mgr.wait(mgr.resume(first["task_id"])["task_id"], 10)
    assert second["tokens"]["input"] == 500  # only the new part


def test_the_delegating_chat_is_saved(balancer, monkeypatch, tmp_path):
    _fake_cli(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "chat-1")
    chats = tmp_path / "claude" / "projects" / "C--shop"
    chats.mkdir(parents=True)
    (chats / "chat-1.jsonl").write_text('{"type":"mode"}\n{"cwd":"C:/shop"}\n{"cwd":"C:/shop/sub"}\n', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    mgr = d.DelegationManager("http://x")
    task = mgr.start("codex", "x", str(tmp_path))["task_id"]
    assert balancer.get(f"/tasks/{task}").json()["parent_chat"] == {
        "adapter_type": "claude", "session_id": "chat-1", "cwd": "C:/shop"}


def test_slow_task_returns_in_progress_then_result(balancer, monkeypatch, tmp_path):
    gate = threading.Event()
    _fake_cli(monkeypatch, gate=gate)
    mgr = d.DelegationManager("http://x")
    started = mgr.start("claude", "long job", str(tmp_path))
    first = mgr.wait(started["task_id"], 0.2)
    assert first["status"] == "in_progress" and "get_delegation_result" in first["hint"]
    gate.set()
    assert mgr.wait(started["task_id"], 10)["status"] == "done"


def test_failure_is_reported_and_recorded(balancer, monkeypatch, tmp_path):
    _fake_cli(monkeypatch, code=2, out="", err="boom")
    mgr = d.DelegationManager("http://x")
    tid = mgr.start("codex", "x", str(tmp_path))["task_id"]
    res = mgr.wait(tid, 10)
    assert res["status"] == "failed" and "boom" in res["error"]
    assert balancer.get(f"/tasks/{tid}").json()["error"] == "boom"


def test_result_from_another_process_is_read_from_balancer(balancer, monkeypatch, tmp_path):
    _fake_cli(monkeypatch)
    tid = d.DelegationManager("http://x").start("codex", "x", str(tmp_path))["task_id"]
    d.DelegationManager("http://x").jobs  # fresh manager has no in-memory job
    first = d.DelegationManager("http://x")
    import time
    for _ in range(50):
        res = first.wait(tid, 0)
        if res["status"] == "done":
            break
        time.sleep(0.05)
    assert res["status"] == "done" and res["result"] == "done!"


def test_child_gets_incremented_depth_and_cannot_delegate_again(balancer, monkeypatch, tmp_path):
    seen = _fake_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    mgr.wait(mgr.start("codex", "x", str(tmp_path))["task_id"], 10)
    assert seen["env"][d.DEPTH_ENV] == "1"
    monkeypatch.setenv(d.DEPTH_ENV, "1")  # we are now inside a delegated agent
    refused = d.DelegationManager("http://x").start("claude", "x", str(tmp_path))
    assert refused["status"] == "refused" and "depth" in refused["error"]


def test_child_commands_disable_mcp_and_limit_permissions(monkeypatch):
    for k in ("A2A_LINK_CLAUDE_PERMISSION_MODE", "A2A_LINK_CLAUDE_ALLOWED_TOOLS", "A2A_LINK_CODEX_SANDBOX"):
        monkeypatch.delenv(k, raising=False)
    claude = d.claude_command("p")
    assert "--strict-mcp-config" in claude and claude[claude.index("--permission-mode") + 1] == "acceptEdits"
    allowed = claude[claude.index("--allowedTools") + 1:]
    assert "Bash(python -m pytest:*)" in allowed and "Bash(git status:*)" in allowed
    assert not any(t.startswith("Bash(git push") or t == "Bash" for t in allowed)
    codex = d.codex_command("p")
    assert codex[codex.index("-s") + 1] == "workspace-write"
    assert "mcp_servers.a2a-link.enabled=false" in codex and codex[-1] == "p"
    monkeypatch.setenv("A2A_LINK_CLAUDE_ALLOWED_TOOLS", "Bash(git status:*), Bash(pytest:*)")
    claude = d.claude_command("p")
    assert claude[claude.index("--allowedTools") + 1:] == ["Bash(git status:*)", "Bash(pytest:*)"]


def test_prompt_preamble_carries_context(monkeypatch, tmp_path):
    monkeypatch.delenv("A2A_LINK_DELEGATE_PREAMBLE", raising=False)
    wrapped = d.wrap_prompt("fix bug", str(tmp_path))
    assert str(tmp_path) in wrapped and wrapped.endswith("fix bug") and "summary" in wrapped
    monkeypatch.setenv("A2A_LINK_DELEGATE_PREAMBLE", "0")
    assert d.wrap_prompt("fix bug", str(tmp_path)) == "fix bug"


def test_claude_is_told_which_commands_it_may_run(monkeypatch, tmp_path):
    for name in ("A2A_LINK_DELEGATE_PREAMBLE", "A2A_LINK_CLAUDE_PERMISSION_MODE", "A2A_LINK_CLAUDE_ALLOWED_TOOLS"):
        monkeypatch.delenv(name, raising=False)
    wrapped = d.wrap_prompt("fix bug", str(tmp_path), agent="claude")
    assert "no wrapper such as rtk" in wrapped and wrapped.endswith("fix bug")
    assert wrapped.count("`python -m unittest`") == 1  # listed once, not per tool
    assert "rtk" not in d.wrap_prompt("fix bug", str(tmp_path), agent="codex")


@pytest.mark.parametrize("allowed, mode, expected", [
    ("Bash(rtk pytest:*), Read(//c/x/**)", None, "`rtk pytest`"),
    ("Bash(git diff)", None, "`git diff`"),
    ("", None, None), ("Bash", None, None), ("Bash(*)", None, None), ("Read", None, None),
    ("Bash(git diff:*)", "bypassPermissions", None),
])
def test_command_note_follows_the_configured_rules(monkeypatch, allowed, mode, expected):
    monkeypatch.setenv("A2A_LINK_CLAUDE_ALLOWED_TOOLS", allowed)
    if mode:
        monkeypatch.setenv("A2A_LINK_CLAUDE_PERMISSION_MODE", mode)
    else:
        monkeypatch.delenv("A2A_LINK_CLAUDE_PERMISSION_MODE", raising=False)
    note = d.commands_note()
    assert (expected in note and "Read" not in note) if expected else note == ""


def test_old_database_gets_result_column(tmp_path):
    path = str(tmp_path / "old.db")
    conn = get_connection(path)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, description TEXT, status TEXT, agent TEXT,"
                 " model_hint TEXT, error TEXT, retry_count INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)")
    init_schema(conn)
    assert "result" in {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}


def test_codex_last_message_file_is_preferred_over_stdout(balancer, monkeypatch, tmp_path):
    def fake(command, cwd, timeout_s, env, **progress):
        Path(command[command.index("-o") + 1]).write_text("FINAL MESSAGE", encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(d, "run_cli_task", fake)
    mgr = d.DelegationManager("http://x")
    res = mgr.wait(mgr.start("codex", "x", str(tmp_path))["task_id"], 10)
    assert res["result"] == "FINAL MESSAGE"



# --- git worktree isolation --------------------------------------------------

import subprocess


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.name", "t"); _git(r, "config", "user.email", "t@t")
    (r / "app.py").write_text("print('v1')\n")
    _git(r, "add", "."); _git(r, "commit", "-q", "-m", "init")
    monkeypatch.setenv("A2A_LINK_WORKTREE_DIR", str(tmp_path / "wts"))
    return r


def _editing_cli(monkeypatch):
    seen = {}

    def fake(command, cwd, timeout_s, env, **progress):
        seen["cwd"], seen["prompt"] = cwd, command[2] if command[0] == "claude" else command[-1]
        Path(cwd, "app.py").write_text("print('v2')\n")
        Path(cwd, "new.txt").write_text("added\n")
        return 0, "edited app.py", ""

    monkeypatch.setattr(d, "run_cli_task", fake)
    return seen


def test_worktree_isolates_child_and_commits_on_its_branch(balancer, monkeypatch, repo, tmp_path):
    seen = _editing_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    res = mgr.wait(mgr.start("claude", "edit", str(repo))["task_id"], 10)
    ws = res["workspace"]
    assert res["status"] == "done" and ws["mode"] == "worktree"
    assert Path(seen["cwd"]).resolve() == Path(ws["path"]).resolve() and str(tmp_path / "wts") in ws["path"]
    assert ws["branch"] in seen["prompt"]  # child is told it is in a worktree
    assert (repo / "app.py").read_text() == "print('v1')\n"  # caller's checkout untouched
    assert not (repo / "new.txt").exists()
    assert "app.py" in ws["changes"] and "new.txt" in ws["changes"] and ws["commit"]
    assert _git(repo, "show", f"{ws['branch']}:app.py") == "print('v2')"
    _git(repo, "merge", "-q", ws["branch"])  # the suggested merge works
    assert (repo / "new.txt").exists()


def test_worktree_warns_about_uncommitted_caller_changes(balancer, monkeypatch, repo):
    _editing_cli(monkeypatch)
    (repo / "wip.txt").write_text("not committed")
    mgr = d.DelegationManager("http://x")
    res = mgr.wait(mgr.start("codex", "edit", str(repo))["task_id"], 10)
    assert any("uncommitted" in w for w in res["workspace"]["warnings"])


def test_isolation_none_runs_in_shared_checkout(balancer, monkeypatch, repo):
    seen = _editing_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    res = mgr.wait(mgr.start("codex", "edit", str(repo), isolation="none")["task_id"], 10)
    assert res["workspace"]["mode"] == "none" and Path(seen["cwd"]) == repo
    assert (repo / "new.txt").exists()


def test_non_repo_falls_back_with_warning_or_fails_when_forced(balancer, monkeypatch, tmp_path):
    _editing_cli(monkeypatch)
    plain = tmp_path / "plain"; plain.mkdir()
    mgr = d.DelegationManager("http://x")
    res = mgr.wait(mgr.start("codex", "edit", str(plain))["task_id"], 10)
    assert res["workspace"]["mode"] == "none" and "not a git repository" in res["workspace"]["warnings"][0]
    forced = mgr.start("codex", "edit", str(plain), isolation="worktree")
    assert forced["status"] == "failed" and "cannot isolate" in forced["error"]


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_balancer_failure_requests_help_without_running_cli(monkeypatch, tmp_path, agent):
    def denied(client, address):
        raise PermissionError("port unavailable")

    monkeypatch.setattr(d, "ensure_balancer", denied)
    seen = _fake_cli(monkeypatch)
    result = d.DelegationManager("http://localhost:8000").start(agent, "task", str(tmp_path))
    assert result["status"] == "needs_human" and "port unavailable" in result["error"]
    assert "Ask the user" in result["hint"] and not seen


@pytest.mark.parametrize("profile,model,effort", [
    ("simple", "gpt-6-luna", "low"), ("standard", "gpt-6.3-astra", "medium"),
    ("complex", "gpt-6.3-astra", "high"), ("critical", "gpt-6.3-astra", "xhigh"),
    ("escalation", "gpt-6.3-astra", "max"), ("ultra", "gpt-6.3-astra", "ultra")])
def test_auto_profile(balancer, monkeypatch, tmp_path, profile, model, effort):
    seen = _fake_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    job = mgr.start("codex", "task", str(tmp_path), title="Plan", profile=profile)
    res = mgr.wait(job["task_id"], 5)
    assert res["title"] == "Plan" and res["estimated_cost"] > 0
    assert model in seen["command"] and f'model_reasoning_effort="{effort}"' in seen["command"]


def test_stop_survives_restart(balancer, tmp_path, monkeypatch):
    import sys
    monkeypatch.setitem(d.AGENT_COMMANDS, "codex", lambda *args: [
        sys.executable, "-c", "import time;time.sleep(30)", "prompt"])
    mgr = d.DelegationManager("http://x")
    tid = mgr.start("codex", "task", str(tmp_path))["task_id"]
    path = "/tasks/" + tid
    assert balancer.post(path + "/cancel", json={"reason":"stop now"}).json()["status"] == "stopping"
    for m in (mgr, d.DelegationManager("http://x")):
        result = m.wait(tid, 8)
        assert result["status"] == "cancelled" and not result["retry_allowed"]
        assert result["reason"] == "stop now"
    assert balancer.post(path + "/complete").status_code == 409
    assert balancer.post(path + "/fail", json={"error":"late"}).status_code == 409


def test_profile_override_usage_and_history(balancer, tmp_path, monkeypatch):
    def fake(command, **kw):
        assert "claude-opus-5-5" in command
        emit = kw["on_line"]
        emit("stdout", '{"type":"system","subtype":"init","session_id":"abc","model":"claude-opus-5-5"}')
        emit("stdout", '{"type":"result","usage":{"input_tokens":100,"cache_read_input_tokens":50,"output_tokens":30}}')
        return 0,"ok",""
    monkeypatch.setattr(d,"run_cli_task",fake)
    mgr = d.DelegationManager("http://x")
    def run():
        return mgr.wait(mgr.start("claude","hi",str(tmp_path),model="claude-opus-5-5",effort="high")["task_id"],5)
    res = run()
    assert res["session_id"] == "abc" and res["observed_cost"] == pytest.approx(.00101)
    assert run()["estimate"]["output"] == 30
    assert mgr.start("codex","x",str(tmp_path),model="unknown")["status"] == "refused"


def test_stop_before_launch_skips_cli(balancer, tmp_path, monkeypatch):
    original = d.prepare
    def prepare(cwd, task_id, isolation):
        balancer.post(f"/tasks/{task_id}/cancel", json={"reason":"early"})
        return original(cwd, task_id, isolation)
    monkeypatch.setattr(d, "prepare", prepare)
    seen = _fake_cli(monkeypatch)
    mgr = d.DelegationManager("http://x")
    result = mgr.wait(mgr.start("codex","x",str(tmp_path))["task_id"], 5)
    assert not seen and result["status"] == "cancelled"


def test_stop_during_finalization_wins(balancer, tmp_path, monkeypatch):
    _fake_cli(monkeypatch)
    def finish(*args):
        tid = balancer.get("/tasks").json()[0]["id"]
        balancer.post(f"/tasks/{tid}/cancel", json={"reason":"late"})
    monkeypatch.setattr(d, "finalize", finish)
    mgr = d.DelegationManager("http://x")
    tid = mgr.start("codex","x",str(tmp_path))["task_id"]
    for m in (mgr, d.DelegationManager("http://x")):
        result = m.wait(tid,5)
        assert result["status"] == "cancelled" and result["reason"] == "late"


def test_no_silent_fallback_with_legacy_balancer(balancer, monkeypatch, tmp_path):
    original = balancer.post
    def post(path, **kw):
        if path == "/tasks":
            kw["json"].pop("selection")
        return original(path, **kw)
    monkeypatch.setattr(balancer,"post",post)
    seen = _fake_cli(monkeypatch)
    result = d.DelegationManager("http://x").start("codex","x",str(tmp_path))
    assert result["status"] == "refused" and not seen


def test_claude_starts_lean_unless_disabled(monkeypatch):
    from mcp_server.delegate import claude_command
    monkeypatch.delenv("A2A_LINK_CLAUDE_LEAN", raising=False)
    command = claude_command("x")
    assert command[command.index("--setting-sources") + 1] == "project,local"
    assert "--disable-slash-commands" in command and "Read" in command[command.index("--tools") + 1]
    monkeypatch.setenv("A2A_LINK_CLAUDE_LEAN", "0")
    assert not {"--setting-sources", "--disable-slash-commands", "--tools"} & set(claude_command("x"))


def test_named_skills_are_validated_and_readable(tmp_path):
    import pytest
    from mcp_server.delegate import claude_command, skill_files
    skill = tmp_path / "SKILL.md"
    skill.write_text("Rules", encoding="utf-8")
    files = skill_files([str(skill)])
    rules = [a for a in claude_command("x", skills=files) if a.startswith("Read(")]
    assert len(rules) == 1 and rules[0].startswith("Read(//") and rules[0].endswith(tmp_path.name + "/**)")
    for bad in ("SKILL.md", str(tmp_path / "missing" / "SKILL.md"), str(tmp_path)):
        with pytest.raises(ValueError):
            skill_files([bad])


def test_lean_claude_keeps_the_users_restrictions(tmp_path, monkeypatch):
    import json
    from mcp_server.delegate import claude_command
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert "--settings" not in claude_command("x")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(*)"], "deny": ["Read(~/.ssh/**)"]}}), encoding="utf-8")
    command = claude_command("x")
    assert json.loads(command[command.index("--settings") + 1]) == {"permissions": {"deny": ["Read(~/.ssh/**)"]}}
    settings.write_text("{broken", encoding="utf-8")
    result = d.DelegationManager("http://x").start("claude", "x", str(tmp_path))
    assert result["status"] == "refused" and "settings.json" in result["error"]

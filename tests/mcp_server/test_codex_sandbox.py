import contextlib
import json

import pytest
from fastapi.testclient import TestClient

import mcp_server.codex_sandbox as cs
import mcp_server.delegate as d
from balancer.app import create_app

FAILURE = ("Failed to create unified exec process: orchestrator_helper_exit_nonzero: "
           "setup helper exited with status Some(1)")


def _command(output=FAILURE, code=-1):
    return {"type": "item.completed", "item": {"type": "command_execution", "command": "git --version",
                                               "aggregated_output": output, "exit_code": code}}


def _message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


@pytest.fixture
def marker(tmp_path, monkeypatch):
    monkeypatch.setattr(cs.sys, "platform", "win32")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv(cs.PORTS_ENV, raising=False)

    def write(ports=(3128, 8081), local_binding=False, text=None):
        path = tmp_path / "codex" / ".sandbox" / "setup_marker.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else json.dumps(
            {"proxy_ports": ports, "allow_local_binding": local_binding}), encoding="utf-8")
        return {"CODEX_HOME": str(tmp_path / "codex")}
    return write


def test_stored_ports_are_passed_on(marker):
    assert cs.proxy_ports_env(marker()) == {cs.PORTS_ENV: "3128,8081"}


@pytest.mark.parametrize("stored", [
    {"ports": []}, {"ports": [3128, 5432]}, {"ports": ["3128"]}, {"ports": [True]}, {"ports": 3128},
    {"local_binding": True}, {"local_binding": None}, {"text": "not json"}, {"text": "[]"}, {"text": "{}"},
])
def test_nothing_is_passed_for_other_settings(marker, stored):
    assert cs.proxy_ports_env(marker(**stored)) == {}


def test_nothing_is_passed_without_a_record_or_off_windows(marker, tmp_path, monkeypatch):
    assert cs.proxy_ports_env({"CODEX_HOME": str(tmp_path / "missing")}) == {}
    env = marker()
    monkeypatch.setattr(cs.sys, "platform", "linux")
    assert cs.proxy_ports_env(env) == {}


def test_a_value_set_by_the_user_wins(marker):
    assert cs.proxy_ports_env({**marker(), cs.PORTS_ENV: "9000"}) == {}


@pytest.mark.parametrize("events, blocked", [
    ([_command()], True),
    ([_command(), _command(code=None)], True),
    ([], False),
    ([_command("1 failed", 1)], False),
    ([_command(), _command("ok", 0)], False),
    ([_command("ok", 0), _command()], False),
    ([_command(FAILURE, 0)], False),  # a command that only prints the text
    ([_command(), {"type": "item.completed", "item": {"type": "file_change", "status": "completed"}}], False),
    ([_command(), {"type": "item.completed", "item": {"type": "file_change", "status": "failed"}}], True),
    ([_command(), "text", {"type": "item.completed", "item": None}], True),
])
def test_blocked_only_when_no_command_or_edit_worked(events, blocked):
    run = cs.BlockedCommands()
    for event in events:
        run.observe(event)
    assert (run.error() is not None) is blocked


@pytest.fixture
def balancer(tmp_path, monkeypatch):
    client = TestClient(create_app(str(tmp_path / "b.db")))
    monkeypatch.setattr(d.DelegationManager, "_client", lambda self: contextlib.nullcontext(client))
    monkeypatch.delenv(d.DEPTH_ENV, raising=False)
    return client


def _run(monkeypatch, tmp_path, agent, events):
    seen = {}

    def fake(command, cwd, timeout_s, env, on_line, **progress):
        seen.update(env)
        for event in events:
            on_line("stdout", json.dumps(event))
        return 0, "\n".join(map(json.dumps, events)), ""

    monkeypatch.setattr(d, "run_cli_task", fake)
    mgr = d.DelegationManager("http://x")
    tid = mgr.start(agent, "x", str(tmp_path), isolation="none")["task_id"]
    return mgr.wait(tid, 10), seen, mgr.log(tid)["log"]


def test_delegation_fails_when_codex_could_not_start_commands(balancer, monkeypatch, tmp_path):
    result, _, _ = _run(monkeypatch, tmp_path, "codex", [_command(), _message("Nothing was changed.")])
    assert result["status"] == "failed"
    assert "orchestrator_helper_exit_nonzero" in result["error"] and "Nothing was changed." in result["error"]
    assert balancer.get(f"/tasks/{result['task_id']}").json()["status"] == "failed"


def test_only_codex_gets_the_ports(balancer, marker, monkeypatch, tmp_path):
    marker()
    result, env, log = _run(monkeypatch, tmp_path, "codex", [_command("ok", 0), _message("Done.")])
    assert result["status"] == "done" and env[cs.PORTS_ENV] == "3128,8081" and "3128,8081" in log
    _, env, _ = _run(monkeypatch, tmp_path, "claude", [])
    assert cs.PORTS_ENV not in env

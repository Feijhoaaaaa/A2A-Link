import json
import time

import pytest
from fastapi.testclient import TestClient

from balancer.app import create_app
from balancer.delegation_profiles import DEFAULTS, price
from mcp_server.delegation_usage import observe


def test_codex_cache_reasoning_and_missing_data():
    rates = json.loads(DEFAULTS.read_text())["agents"]["codex"]["rates"]
    meta = {"model": "gpt-6.3-astra"}
    assert price(None, rates[meta["model"]]) is None
    assert price({"input": 1, "output": 1}, None) is None
    event = {"type": "turn.completed", "usage": {"input_tokens": 24500,
             "cached_input_tokens": 18000, "output_tokens": 3200, "reasoning_output_tokens": 1800}}
    observe(meta, event, rates)
    assert meta["observed_cost"] == pytest.approx(4.68)
    observe(meta, event, rates)
    assert meta["observed_cost"] == pytest.approx(9.36)
    assert meta["tokens"]["reasoning"] == 3600


def test_choose_lowest_cost_above_floor_and_respect_override(tmp_path, monkeypatch):
    cfg = json.loads(DEFAULTS.read_text())
    codex = cfg["agents"]["codex"]
    codex["alternatives"] = {"simple": [codex["task_types"]["standard"]]}
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("A2A_LINK_PROFILE_CONFIG", str(path))
    c = TestClient(create_app(str(tmp_path / "test.db")))

    def choose(**kw):
        r = c.post("/tasks", json={"description":"x", "model_hint":"codex","selection":kw})
        return r.json()["selection"]

    assert choose(profile="simple")["model"] == "gpt-6-luna"
    codex["rates"]["gpt-6-luna"]["input"] = 10000
    path.write_text(json.dumps(cfg))
    assert choose(profile="simple")["model"] == "gpt-6.3-astra"
    assert choose(profile="simple", model="gpt-6-luna")["model"] == "gpt-6-luna"
    assert choose(profile="critical")["effort"] == "xhigh"


def test_exhausted_quota_refuses_before_launch(tmp_path):
    c = TestClient(create_app(str(tmp_path / "test.db")))
    c.post("/usage", json={"agent":"claude","weekly_pct_used":100,"weekly_resets_at":time.time()+300}).raise_for_status()
    r = c.post("/tasks", json={"description":"x", "model_hint":"claude","selection":{}})
    assert r.status_code == 422 and "limit reached" in r.text
    assert c.get("/tasks").json() == []


def test_unconfirmed_stop_is_a_failure(tmp_path):
    c = TestClient(create_app(str(tmp_path / "test.db")))
    r = c.post("/tasks", json={"description":"x", "model_hint":"codex","selection":{}})
    path = "/tasks/" + r.json()["id"]
    c.post(path+"/claim", json={"agent":"codex"}).raise_for_status()
    c.post(path+"/cancel", json={}).raise_for_status()
    c.post(path+"/fail", json={"stop_failed":True, "error":"termination failed"}).raise_for_status()
    outcome = c.get(path).json()
    assert outcome["status"] == "failed" and "cancelled_by" not in outcome


def test_samples_from_another_startup_context_do_not_change_the_choice(tmp_path):
    import json
    from types import SimpleNamespace
    from balancer.db import get_connection, init_schema
    from balancer.delegation_profiles import CLAUDE_STARTUP_TOKENS, plan
    conn = get_connection(str(tmp_path / "samples.db"))
    init_schema(conn)
    request = SimpleNamespace(profile="simple", model=None, effort=None, orchestrator=None,
                              title=None, selection_reason=None)
    first = plan(conn, "claude", "Example", request, [])
    assert first["effort"] == "low" and first["startup"] == CLAUDE_STARTUP_TOKENS
    old = {"profile": "simple", "model": first["model"], "effort": "low",
           "tokens": {"input": 50465, "cached": 50461, "output": 439, "write_1h": 51999}}
    conn.execute("INSERT INTO tasks (id, description, status, agent, delegation, created_at) "
                 "VALUES ('old', 'x', 'done', 'claude', ?, '2026-12-23')", (json.dumps(old),))
    again = plan(conn, "claude", "Example", request, [])
    assert (again["effort"], again["sample_count"]) == ("low", 0)


def test_a_stop_finishes_when_the_worker_is_gone(tmp_path, monkeypatch):
    import balancer.app as app_module
    c = TestClient(create_app(str(tmp_path / "test.db")))
    path = "/tasks/" + c.post("/tasks", json={"description":"x", "model_hint":"codex","selection":{}}).json()["id"]
    c.post(path+"/claim", json={"agent":"codex"}).raise_for_status()
    c.post(path+"/progress", json={}).raise_for_status()
    c.post(path+"/cancel", json={"reason":"enough"}).raise_for_status()
    assert c.get(path).json()["status"] == "stopping"
    monkeypatch.setattr(app_module, "ORPHAN_AFTER_S", 0)
    outcome = c.get(path).json()
    assert outcome["status"] == "cancelled" and outcome["reason"] == "enough"
    assert "could not be confirmed" in outcome["error"]
    # A worker that was only unreachable must still stop its agent.
    assert c.post(path+"/progress", json={}).json()["status"] == "stopping"

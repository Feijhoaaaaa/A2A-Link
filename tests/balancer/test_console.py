from fastapi.testclient import TestClient
from balancer.app import create_app
import pytest


def test_console(tmp_path, monkeypatch):
    monkeypatch.setenv("A2A_LINK_PROJECTS", '{"Demo": "' + tmp_path.as_posix() + '"}')
    with TestClient(create_app(str(tmp_path / "a.db"))) as client:
        for path in ("/", "/dashboard", "/docs", "/redoc"):
            page = client.get(path)
            assert page.status_code == 200 and 'id="projectPicker"' in page.text
            assert 'lang="en"' in page.text
        assert client.get("/projects").json()["projects"] == ["Demo"]
        assert client.get("/projects/Unknown/git").status_code == 404
        assert client.get("/projects/Demo/git").json()["commits"] == []
        assert client.get("/test-deliveries?wait_s=0").json()["deliveries"] == []


def test_old_server_rejected():
    import httpx
    from mcp_server.balancer_startup import _ready
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"info":{"title":"A2A_Link balancer"}, "paths":{"/tasks":{}}})
    )) as c:
        with pytest.raises(RuntimeError, match="incompatible"):
            _ready(c)


def test_delegation_events_do_not_copy_chat_content():
    from mcp_server.delegation_usage import observe
    meta = {}
    observe(meta, {"type": "item.completed", "item": {"type": "agent_message", "text": "PRIVATE"}}, {})
    observe(meta, {"type": "assistant", "message": {"content": [{"type":"tool_use","input":"PRIVATE"}]}}, {})
    assert meta == {"message_count": 1, "tool_count": 1}


def test_dispatcher_waits_for_schema_after_404():
    from mcp_server.issue_runner import IssueRunner
    from mcp_server.issue_service import IssueAPIError
    from unittest.mock import Mock
    runner = Mock()
    runner.run_dispatcher_once.side_effect = [IssueAPIError(404, {}), 0]
    runner.service.supports_deliveries.side_effect = [False, True]
    stop = Mock()
    stop.is_set.return_value = False
    stop.wait.side_effect = [False, False, True]
    IssueRunner._dispatch_loop(runner, stop, 20, 10)
    assert runner.service.supports_deliveries.call_count == 2
    assert runner.run_dispatcher_once.call_count == 2


def test_project_assigned_by_directory(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("A2A_LINK_PROJECTS", json.dumps({"One": str(tmp_path), "Two":str(tmp_path / "sub")}))
    with TestClient(create_app(str(tmp_path / "a.db"))) as client:
        for folder, expected in [(tmp_path / "sub" / "src", "Two"), (tmp_path.parent, "Unassigned")]:
            result = client.post("/tasks",json={"model_hint":"codex","description":"Example",
                "selection":{"profile":"simple","source_dir":str(folder)}})
            assert result.json()["selection"]["project"] == expected


def test_clones_and_worktrees_belong_to_the_project(tmp_path, monkeypatch):
    import json
    import subprocess

    def git(cwd, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd,
                       check=True, capture_output=True)
    main = tmp_path / "Shop"
    main.mkdir()
    git(main, "init")
    git(main, "commit", "--allow-empty", "-m", "x")
    git(main, "remote", "add", "origin", "https://example.test/me/shop.git")
    git(main, "worktree", "add", str(tmp_path / "elsewhere"))
    clone, other = tmp_path / "shop-analysis", tmp_path / "other"
    for folder in (clone, other):
        folder.mkdir()
        git(folder, "init")
    git(clone, "remote", "add", "origin", "https://example.test/me/shop")
    monkeypatch.setenv("A2A_LINK_PROJECTS", json.dumps({"Shop": str(main)}))
    with TestClient(create_app(str(tmp_path / "db.sqlite"))) as client:
        for folder, expected in ((tmp_path / "elsewhere", "Shop"), (clone, "Shop"), (other, "Unassigned")):
            task = client.post("/tasks", json={"description": "x", "model_hint": "codex",
                                               "selection": {"source_dir": str(folder)}}).json()
            assert client.get(f"/tasks/{task['id']}").json()["project"] == expected


def test_private_usage_requires_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("A2A_LINK_READ_CODEX_USAGE", raising=False)
    monkeypatch.setattr("balancer.app.codex_windows", lambda: pytest.fail("Private sessions accessed"))
    with TestClient(create_app(str(tmp_path / "db"))) as client:
        assert client.get("/usage").json() == []


def test_history_from_local_a2a_log(tmp_path, monkeypatch):
    import json
    from balancer.tasklog import TaskLog
    monkeypatch.setenv("A2A_LINK_PROJECTS", json.dumps({"Example":str(tmp_path)}))
    with TestClient(create_app(str(tmp_path / "db"))) as client:
        tid = client.post("/tasks",json={"description":"demo"}).json()["id"]
        TaskLog(tid).write(f"working directory: {tmp_path}")
        assert client.get(f"/tasks/{tid}").json()["project"] == "Example"
        assert client.get("/events?once=true").text.find('"project": "Example"') >= 0


def test_settings_file_applies_without_environment(_isolated_a2a_home, tmp_path, monkeypatch):
    import json
    from balancer import settings, tasklog
    monkeypatch.delenv("A2A_LINK_PROJECTS", raising=False)
    monkeypatch.delenv("A2A_LINK_READ_CODEX_USAGE", raising=False)
    assert settings.projects() is None and settings.read_codex_usage() is False
    tasklog.home().mkdir(parents=True, exist_ok=True)
    (tasklog.home() / "balancer.json").write_text(json.dumps(
        {"projects": {"File": str(tmp_path)}, "read_codex_usage": True}), encoding="utf-8")
    with TestClient(create_app(str(tmp_path / "s.db"))) as client:
        assert client.get("/projects").json()["projects"] == ["File"]
    assert settings.read_codex_usage() is True
    monkeypatch.setenv("A2A_LINK_READ_CODEX_USAGE", "0")
    assert settings.read_codex_usage() is False


def test_any_repository_added_without_restart(_isolated_a2a_home, tmp_path, monkeypatch):
    import json
    import subprocess
    from click.testing import CliRunner
    from balancer import tasklog
    from balancer.cli import main
    monkeypatch.delenv("A2A_LINK_PROJECTS", raising=False)
    tasklog.home().mkdir(parents=True, exist_ok=True)
    config = tasklog.home() / "balancer.json"
    config.write_text(json.dumps({"projects": {"First": str(tmp_path)}, "read_codex_usage": True}))
    repo = tmp_path / "Żółty projekt"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    run = lambda *args: CliRunner().invoke(main, ["add-project", *map(str, args)])
    with TestClient(create_app(str(tmp_path / "s.db"))) as client:
        assert run(repo / "src").exit_code == 0
        assert client.get("/projects").json()["projects"] == ["First", "Żółty projekt"]
        assert client.get("/projects/Żółty projekt/git").status_code == 200
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert saved["read_codex_usage"] is True
        assert saved["projects"]["Żółty projekt"] == repo.resolve().as_posix()
        assert run(repo).exit_code == 0  # already present
        assert run(repo, "--name", "First").exit_code != 0  # never repoints a project
        assert run(repo, "--name", "a/b").exit_code != 0
        assert run(tmp_path).exit_code != 0  # not a repository
        assert json.loads(config.read_text(encoding="utf-8")) == saved
        config.write_text("{broken")
        assert client.get("/projects").json()["projects"] == ["First", "Żółty projekt"]
    monkeypatch.setenv("A2A_LINK_PROJECTS", "{}")
    assert "A2A_LINK_PROJECTS" in run(repo).output

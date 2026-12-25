"""Agent-facing test jobs: approval, the on-demand runner and condensed results."""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp_types import ElicitResult

import mcp_server.server as server_module
from balancer.app import create_app
from balancer.cli import main as cli
from mcp_server import local_runner, project_tests
from mcp_server.issue_service import IssueAPIError, IssueService
from mcp_server.server import build_server
from mcp_server.test_runner import ProfileError, RunnerSettings
from tests.mcp_server.test_server_mcp import MODES, _call, _payload


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd,
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "Shop"
    root.mkdir()
    (root / "test_shop.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-m", "init")
    return root


@pytest.fixture
def no_submit(monkeypatch):
    sent = []
    monkeypatch.setattr(server_module, "ensure_balancer", lambda *_: None)
    monkeypatch.setattr(server_module, "submit",
                        lambda _s, project, name, command: sent.append((project.name, name, command))
                        or {"status": "queued", "request_id": "r"})
    monkeypatch.setattr(server_module, "run_after_approval", lambda *_: "later")
    monkeypatch.setattr(server_module, "start_runs", lambda runs: None)
    return sent


COMMAND = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def answer(approve, asked):
    async def callback(_context, params):
        asked.append(params.message)
        return ElicitResult(action="accept", content={"approve": approve})
    return callback


@MODES
def test_a_command_is_approved_once_and_again_after_a_change(repo, no_submit, mode):
    server, asked = build_server(), []
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    for call in (args, args, {"cwd": str(repo), "name": "unit"}):
        _, res = _call(server, "start_tests", call, answer(True, asked), mode)
        assert _payload(res)["status"] == "queued"
    assert len(asked) == 1 and "pytest" in asked[0] and "Shop" in asked[0]
    _, res = _call(server, "start_tests", {**args, "command": [*COMMAND, "--lf"]}, answer(False, asked), mode)
    assert _payload(res)["status"] == "rejected" and len(asked) == 2
    _, res = _call(server, "list_tests", {"cwd": str(repo)}, mode=mode)
    assert "--lf" not in _payload(res)["tests"]["unit"]["command"]
    assert len(no_submit) == 3 and project_tests.TestStore().pending() == {}


def test_a_cancelled_question_leaves_a_proposal_for_the_terminal(repo, no_submit, monkeypatch):
    monkeypatch.setattr("balancer.cli._interactive", lambda: True)
    async def cancel(_context, _params):
        return ElicitResult(action="cancel")
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    _, res = _call(build_server(), "start_tests", args, cancel)
    out = _payload(res)
    assert out["status"] == "needs_approval" and no_submit == []
    proposal = out["hint"].split()[-1]
    result = CliRunner().invoke(cli, ["approve-test", proposal], input="y\n")
    assert result.exit_code == 0 and "pytest" in result.output, result.output
    _, res = _call(build_server(), "start_tests", {"cwd": str(repo), "name": "unit"})
    assert _payload(res)["status"] == "queued"


def test_invalid_calls_explain_themselves_without_asking(repo, no_submit, tmp_path):
    server = build_server()
    for change, text in (({"name": "unit"}, "unknown test"), ({"command": ["no-such-program-x"]}, "not found"),
                         ({"command": COMMAND, "directory": ".."}, "inside the project"),
                         ({"command": COMMAND, "name": "../x"}, "name must be"),
                         ({"command": COMMAND, "cwd": str(tmp_path)}, "Git repository")):
        _, res = _call(server, "start_tests", {"cwd": str(repo), "name": "unit", **change})
        assert text in _payload(res)["error"], change
    assert no_submit == []


def test_worktrees_share_approvals_and_the_project_environment(repo, tmp_path):
    tool = repo / ".venv" / ("tool.exe" if os.name == "nt" else "tool")
    tool.parent.mkdir()
    tool.write_bytes(b"")
    tool.chmod(0o755)
    git(repo, "worktree", "add", str(tmp_path / "wt"))
    worktree = project_tests.find_project(str(tmp_path / "wt"))
    command = project_tests.make_command(worktree, [f".venv/{tool.name}"])
    assert os.path.samefile(command.argv[0], tool)
    store = project_tests.TestStore()
    store.approve(store.propose(worktree, "unit", command))
    main = project_tests.find_project(str(repo))
    assert store.tests(main) == {"unit": command} and worktree.root != main.root


def test_the_runner_accepts_only_exact_approved_commands(repo):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, COMMAND)
    proposal = store.propose(project, "unit", command)
    with pytest.raises(ProfileError):
        local_runner.ApprovedTests().resolve(proposal)
    store.approve(proposal)
    assert local_runner.ApprovedTests().resolve(proposal).argv == command.argv
    store.approve(store.propose(project, "unit", project_tests.make_command(project, [*COMMAND, "-x"])))
    with pytest.raises(ProfileError):
        local_runner.ApprovedTests().resolve(proposal)


def test_registration_needs_the_local_secret(tmp_path, monkeypatch):
    monkeypatch.delenv("A2A_LINK_RUNNER_REGISTRATION_TOKEN", raising=False)
    api = TestClient(create_app(str(tmp_path / "reg.db")))
    body = {"runner_id": "local-x", "labels": ["windows"], "platform": "windows", "rotate": True}

    def register(secret):
        return api.post("/runners/register", headers={"Authorization": f"Bearer {secret}"}, json=body)
    assert register("anything").status_code == 503
    secret = local_runner._registration_secret()
    assert register("anything").status_code == 401
    assert register(secret).status_code == 200


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A real balancer on a free port."""
    monkeypatch.delenv("A2A_LINK_RUNNER_REGISTRATION_TOKEN", raising=False)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(create_app(str(tmp_path / "live.db")), log_config=None))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield IssueService(url)
    server.should_exit = True
    thread.join(10)


def approve(repo, argv):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, argv)
    store.approve(store.propose(project, "unit", command))
    return project, command


def finish(service, request_id, **kw):
    for _ in range(3):
        out = project_tests.fetch_result(service, request_id, 40, **kw)
        if out["status"] in project_tests.FINAL_STATES:
            return out
    raise AssertionError(out)


def test_tests_run_in_a_separate_runner_and_report_only_the_failure(repo, live, monkeypatch):
    (repo / "test_shop.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(200))\ndef test_ok(n): pass\n"
        "def test_price(): assert 2 + 2 == 5\n", encoding="utf-8")
    started = []
    spawn = subprocess.Popen

    def track(argv, *args, **options):
        process = spawn(argv, *args, **options)
        if "mcp_server.local_runner" in argv:
            started.append(process)
        return process
    monkeypatch.setattr(local_runner.subprocess, "Popen", track)
    try:
        project, command = approve(repo, COMMAND)
        sent = project_tests.submit(live, project, "unit", command)
        (repo / "test_shop.py").write_text("def test_later_edit(): pass\n", encoding="utf-8")
        out = finish(live, sent["request_id"], log_lines=5)
        assert out["status"] == "failed" and "1 failed, 200 passed" in out["summary"]
        assert "test_price" in out["failures"] and "test_ok" not in out["failures"]
        assert "1 failed" in list(out["log"].values())[0]
        second = project_tests.submit(live, project, "unit", command)
        out = finish(live, second["request_id"])
        assert out["status"] == "succeeded" and out["summary"].startswith("1 passed")
        assert "failures" not in out
        assert len(started) == 1, "one runner serves both requests"
        assert list((project_tests.link_home() / "participant-snapshots").iterdir()) == []
    finally:
        for process in started:
            process.kill()
            process.wait(10)


def test_a_runner_that_is_still_starting_is_not_started_twice(monkeypatch):
    started = []
    monkeypatch.setattr(local_runner.subprocess, "Popen", lambda argv, **_: started.append(argv))
    for _ in range(3):
        local_runner.ensure_local_runner("http://127.0.0.1:1")
    assert len(started) == 1
    marker = local_runner.runner_dir() / "starting"
    os.utime(marker, (time.time() + 1, time.time() + 1))  # file times can run ahead of the clock
    local_runner.ensure_local_runner("http://127.0.0.1:1")
    assert len(started) == 1
    os.utime(marker, (time.time() - 60, time.time() - 60))  # it never came up
    local_runner.ensure_local_runner("http://127.0.0.1:1")
    assert len(started) == 2


@pytest.mark.skipif(os.name != "nt", reason="the named program exists only on Windows")
def test_the_server_starts_the_runner_with_python(monkeypatch):
    started = []
    monkeypatch.setattr(local_runner.sys, "executable", "C:/venv/app/A2A Link.exe")
    monkeypatch.setattr(local_runner.subprocess, "Popen", lambda argv, **_: started.append(argv))
    local_runner.ensure_local_runner("http://127.0.0.1:1")
    assert started[0][0].lower().endswith("python.exe")


def test_a_runner_that_died_mid_job_does_not_block_later_tests(repo, live, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    (local_runner.runner_dir() / "state.json").write_text('{"generation": 0, "busy": true}', encoding="utf-8")
    project, command = approve(repo, COMMAND)
    sent = project_tests.submit(live, project, "unit", command)
    code = local_runner.serve(live.base_url, idle_exit_s=0.5, settings=RunnerSettings(idle_poll_s=0.1))
    out = project_tests.fetch_result(live, sent["request_id"])
    assert code == 0 and out["status"] == "succeeded", out
    view = httpx.get(f"{live.base_url}/test-requests/{sent['request_id']}").json()
    assert view["jobs"][0]["runner_id"] == f"local-{project_tests.PLATFORM}-2"


def test_a_queued_job_says_why_it_waits(repo, live, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    project, command = approve(repo, COMMAND)
    sent = project_tests.submit(live, project, "unit", command)
    (local_runner.runner_dir() / "runner.log").write_text("registration refused (HTTP 503)", encoding="utf-8")
    out = project_tests.fetch_result(live, sent["request_id"])
    assert out["status"] == "queued" and "HTTP 503" in out["hint"]


def test_an_agent_asks_and_learns_only_the_outcome(repo, live, monkeypatch, tmp_path):
    monkeypatch.setattr(server_module, "BALANCER_URL", live.base_url)
    server = build_server()
    ask = {"argv": [sys.executable, "-c", "print('hello')"], "cwd": str(repo), "reason": "Check"}
    _, res = _call(server, "ask_user_to_run", ask)
    out = _payload(res)
    assert out["status"] == "waiting" and out["url"].endswith("/dashboard#terminalPage")
    _, res = _call(server, "get_user_command_result", {"request_id": out["request_id"], "wait_s": 0})
    assert _payload(res)["status"] == "waiting"
    httpx.post(f"{live.base_url}/user-commands/{out['request_id']}/approve",
               headers={"Sec-Fetch-Site": "same-origin"}).raise_for_status()
    _, res = _call(server, "get_user_command_result", {"request_id": out["request_id"], "wait_s": 20})
    assert _payload(res)["status"] == "succeeded" and "hello" in _payload(res)["output"]


def test_the_users_own_deny_rule_also_blocks_asking(repo, tmp_path, monkeypatch):
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"allowed_roots": [str(repo)], "commands": {
        "git": {"rules": [{"prefix": ["push"], "level": "deny"}]}}}), encoding="utf-8")
    monkeypatch.setenv("A2A_LINK_POLICY", str(policy))
    _, res = _call(build_server(), "ask_user_to_run", {"argv": ["git", "push"], "cwd": str(repo), "reason": "x"})
    assert _payload(res)["status"] == "refused" and "policy" in _payload(res)["error"]


@MODES
def test_declining_rejects_the_proposal(repo, no_submit, mode):
    async def decline(_context, _params):
        return ElicitResult(action="decline")
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    _, res = _call(build_server(), "start_tests", args, decline, mode)
    assert _payload(res)["status"] == "rejected" and no_submit == []
    assert project_tests.TestStore().pending() == {}


@MODES
def test_a_client_without_elicitation_gets_the_proposal(repo, no_submit, mode):
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    _, res = _call(build_server(), "start_tests", args, mode=mode)
    out = _payload(res)
    assert out["status"] == "needs_approval" and no_submit == []
    assert out["hint"].split()[-1] in project_tests.TestStore().pending()


def test_a_piped_answer_cannot_approve(repo):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    proposal = store.propose(project, "unit", project_tests.make_command(project, COMMAND))
    result = CliRunner().invoke(cli, ["approve-test", proposal], input="y\n")
    assert result.exit_code and store.tests(project) == {} and proposal in store.pending()


def test_parallel_changes_keep_every_proposal(repo):
    project = project_tests.find_project(str(repo))
    command = project_tests.make_command(project, COMMAND)
    threads = [threading.Thread(target=lambda n=n: project_tests.TestStore().propose(project, f"t{n}", command))
               for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(project_tests.TestStore().pending()) == 12


def test_an_empty_registration_secret_is_replaced():
    path = project_tests.link_home() / local_runner.LOCAL_REGISTRATION_FILE
    path.write_text("", encoding="utf-8")
    secret = local_runner._registration_secret()
    assert len(secret) > 30 and local_runner._registration_secret() == secret


def test_a_waiting_test_is_approved_only_on_the_dashboard(repo, tmp_path):
    api = TestClient(create_app(str(tmp_path / "approve.db")))
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, COMMAND)
    proposal = store.propose(project, "unit", command)
    assert f'"id": "{proposal}"' in api.get("/events?once=true").text
    assert api.post(f"/test-approvals/{proposal}/approve").status_code == 403
    assert store.tests(project) == {}
    page = {"Sec-Fetch-Site": "same-origin"}
    assert api.post(f"/test-approvals/{proposal}/approve", headers=page).json() == {"status": "approved"}
    assert store.tests(project) == {"unit": command}
    assert api.post(f"/test-approvals/{proposal}/approve", headers=page).status_code == 404
    other = store.propose(project, "other", command)
    api.post(f"/test-approvals/{other}/reject", headers=page).raise_for_status()
    assert store.pending() == {} and "other" not in store.tests(project)


def test_an_approval_form_stays_valid_for_a_day(monkeypatch):
    seen = []
    original = server_module.RequestStateSecurity.ephemeral
    monkeypatch.setattr(server_module.RequestStateSecurity, "ephemeral",
                        lambda **kw: seen.append(kw["ttl"]) or original(**kw))
    build_server()
    assert seen == [24 * 3600]


def finished(state):
    return {"status": state, "request_id": "r"}


def wait_for(monkeypatch, *answers):
    """Run `a2a-link wait-tests` against scripted results; an exception is raised instead."""
    left = list(answers)

    def fetch(_service, _request_id, _wait_s):
        value = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(project_tests, "fetch_result", fetch)
    monkeypatch.setattr(project_tests, "RETRY_S", 0)
    return CliRunner().invoke(cli, ["wait-tests", "r"])


def test_wait_ends_with_the_result_of_the_tests(monkeypatch):
    result = wait_for(monkeypatch, finished("queued"), httpx.ConnectError("restarting"), finished("running"),
                      finished("succeeded"))
    assert result.exit_code == 0 and json.loads(result.stdout)["status"] == "succeeded"
    assert wait_for(monkeypatch, finished("failed")).exit_code == 1
    assert wait_for(monkeypatch, finished("lost")).exit_code == 1


def test_wait_gives_up_when_nothing_runs_the_tests(monkeypatch):
    stuck = wait_for(monkeypatch, {**finished("queued"), "hint": "The local runner is not running. boom"})
    assert stuck.exit_code == 2 and "boom" in stuck.stdout
    offline = wait_for(monkeypatch, httpx.ConnectError("refused"))
    assert offline.exit_code == 2 and "refused" in offline.stdout
    unknown = wait_for(monkeypatch, IssueAPIError(404, {"detail": "no such request"}))
    assert unknown.exit_code == 2 and "no such request" in unknown.stdout


def test_started_tests_name_the_command_that_waits(repo, no_submit):
    _, res = _call(build_server(), "start_tests", {"cwd": str(repo), "name": "unit", "command": COMMAND},
                   answer(True, []))
    assert _payload(res)["wait"].endswith(" wait-tests r")


def test_the_request_list_names_the_test_and_its_failures(repo, tmp_path):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, COMMAND)
    store.approve(store.propose(project, "unit tests", command))
    old = project_tests.profile_id(project.key, project.name, "unit tests",
                                   project_tests.make_command(project, [*COMMAND, "--lf"]))
    named = store.names([old, "Other-full-0123456789ab", "a2a-full-suite", {"argv": ["x"]}])
    assert named == [{"project": "Shop", "name": "unit tests", "runs_on": None},
                     {"project": None, "name": "Other-full", "runs_on": None},
                     {"project": None, "name": "a2a-full-suite", "runs_on": None}, None]
    current = project_tests.profile_id(project.key, project.name, "unit tests", command)
    here = project_tests.runs_on(command)
    assert store.names([current])[0]["runs_on"] == here
    store.approve(store.propose(project, "unit tests", project_tests.make_command(project, [*COMMAND, "-x"])))
    assert store.names([current])[0]["runs_on"] == here, "a replaced command keeps its place in the history"


def test_a_trusted_project_is_not_asked_again(repo, no_submit, tmp_path):
    api, page = TestClient(create_app(str(tmp_path / "trust.db"))), {"Sec-Fetch-Site": "same-origin"}
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    first = store.propose(project, "unit", project_tests.make_command(project, COMMAND))
    store.propose(project, "slow", project_tests.make_command(project, [*COMMAND, "-x"]))
    assert api.post(f"/test-approvals/{first}/trust").status_code == 403
    api.post(f"/test-approvals/{first}/trust", headers=page).raise_for_status()
    assert store.pending() == {} and set(store.tests(project)) == {"unit", "slow"}
    args = {"cwd": str(repo), "name": "new", "command": [*COMMAND, "--lf"]}
    asked = []
    _, res = _call(build_server(), "start_tests", args, answer(False, asked))
    assert _payload(res)["status"] == "queued" and asked == []
    [row] = store.projects()
    assert row["trusted"] and api.post(f"/test-projects/{row['id']}/ask").status_code == 403
    api.post(f"/test-projects/{row['id']}/ask", headers=page).raise_for_status()
    _, res = _call(build_server(), "start_tests", {**args, "name": "newer"})
    assert _payload(res)["status"] == "needs_approval" and _payload(res)["approval_id"] in store.pending()


def test_the_chat_form_can_allow_the_whole_project(repo, no_submit):
    async def always(_context, _params):
        return ElicitResult(action="accept", content={"approve": True, "whole_project": True})
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    _call(build_server(), "start_tests", args, always)
    _, res = _call(build_server(), "start_tests", {**args, "name": "second"})
    assert _payload(res)["status"] == "queued"


def test_trust_covers_only_its_own_project(repo, tmp_path):
    other = tmp_path / "Other"
    other.mkdir()
    git(other, "init")
    store = project_tests.TestStore()
    mine, theirs = (project_tests.find_project(str(path)) for path in (repo, other))
    command = project_tests.make_command(mine, COMMAND)
    store.trust_project_of(store.propose(mine, "unit", command))
    assert store.allows(mine, "any", command) and not store.allows(theirs, "unit", command)
    assert not store.save_allowed(theirs, "unit", command) and store.tests(theirs) == {}


def test_the_process_count_is_kept_without_asking(repo, no_submit):
    server, asked = build_server(), []
    args = {"cwd": str(repo), "name": "unit"}
    for extra in ({"command": COMMAND}, {"workers": 1}, {"command": COMMAND}, {}):
        _, res = _call(server, "start_tests", {**args, **extra}, answer(True, asked))
        assert _payload(res)["status"] == "queued"
    assert len(asked) == 1 and [sent[2].workers for sent in no_submit] == [None, 1, 1, 1]
    _, res = _call(server, "start_tests", {**args, "workers": 0}, answer(True, asked))
    assert no_submit[-1][2].workers is None and len(asked) == 1
    _, res = _call(server, "start_tests", {**args, "workers": 999})
    assert "workers must be" in _payload(res)["error"]


def test_a_queued_job_survives_a_replaced_command_only_while_it_is_allowed(repo):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    first, second = (project_tests.make_command(project, [*COMMAND, *more]) for more in ([], ["-x"]))
    queued = store.propose(project, "unit", first)
    store.trust_project_of(queued)
    assert store.save_allowed(project, "unit", second) and store.find(queued) == first
    store.set_trusted(store.projects()[0]["id"], False)
    assert store.find(queued) is None


@pytest.mark.parametrize("argv, place", [
    (["C:/app/.venv/Scripts/python.exe", "-m", "pytest", "tests/wsl"], "Windows"),
    (["C:/Windows/system32/wsl.exe", "-d", "Ubuntu-24.04", "--", "python3", "-m", "pytest"], "WSL · Ubuntu-24.04"),
    (["C:/Windows/system32/cmd.exe", "/d", "/c", "cd backend && wsl -d Tests -- pytest"], "WSL · Tests"),
    (["C:/Windows/system32/cmd.exe", "/d", "/c", "cd backend && python -m pytest -q"], "Windows")])
def test_the_place_names_windows_or_the_wsl_distribution(argv, place, monkeypatch):
    monkeypatch.setattr(project_tests, "PLATFORM", "windows")
    assert project_tests.runs_on(project_tests.TestCommand(tuple(argv))) == place


@pytest.mark.parametrize("argv, workers, xdist, expected", [
    (["py/python.exe", "-m", "pytest", "-q"], None, True, 8),
    (["cmd.exe", "/c", "prepare && py/python.exe -m pytest -q"], None, True, 8),
    (["py/python.exe", "-m", "pytest", "-q"], None, False, None),
    (["py/python.exe", "-m", "pytest", "-n", "4"], None, True, None),
    (["py/python.exe", "-m", "pytest", "-q"], 1, True, None),
    (["py/python.exe", "-m", "pytest", "-q"], 3, True, 3),
    (["py/python.exe", "scripts/pre-push.py"], None, True, None),
    (["py/python.exe", "scripts/pre-push.py"], 4, True, 4)])
def test_pytest_uses_half_of_the_cpus_unless_told_otherwise(argv, workers, xdist, expected, monkeypatch):
    seen = []
    monkeypatch.setattr(local_runner, "_has_xdist", lambda python: seen.append(python) or xdist)
    command = project_tests.TestCommand(tuple(argv), workers=workers)
    assert local_runner.choose_workers(command, 16) == expected
    assert all(python == ["py/python.exe"] for python in seen)


def test_a_test_starts_by_itself_after_the_approval(repo, live, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    monkeypatch.setattr(server_module, "BALANCER_URL", live.base_url)
    monkeypatch.setattr(server_module, "ISSUES", live)
    args = {"cwd": str(repo), "name": "unit", "command": COMMAND}
    _, res = _call(build_server(), "start_tests", args)
    out = _payload(res)
    assert out["status"] == "needs_approval" and out["starts_after_approval"], out
    request_id = out["request_id"]
    assert _payload(_call(build_server(), "start_tests", args)[1])["request_id"] == request_id
    assert project_tests.fetch_result(live, request_id)["status"] == "needs_approval"
    (repo / "test_shop.py").write_text("def test_later_edit(): assert False\n", encoding="utf-8")
    page = {"Sec-Fetch-Site": "same-origin"}
    httpx.post(f"{live.base_url}/test-approvals/{out['approval_id']}/approve", headers=page).raise_for_status()
    for _ in range(100):
        if httpx.get(f"{live.base_url}/test-requests/{request_id}").status_code == 200:
            break
        time.sleep(0.1)
    local_runner.serve(live.base_url, idle_exit_s=0.5, settings=RunnerSettings(idle_poll_s=0.1))
    done = project_tests.fetch_result(live, request_id)
    assert done["status"] == "succeeded", done  # the code from the moment of the request


def test_an_approval_during_the_copy_still_starts_the_test(repo, no_submit, monkeypatch):
    def approved_meanwhile(_service, _project, proposal, _command):
        project_tests.TestStore().approve(proposal)
    monkeypatch.setattr(server_module, "run_after_approval", approved_meanwhile)
    _, res = _call(build_server(), "start_tests", {"cwd": str(repo), "name": "unit", "command": COMMAND})
    assert _payload(res)["status"] == "queued" and len(no_submit) == 1


def test_a_rejected_or_failed_start_is_reported(repo, live):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, COMMAND)
    first = store.propose(project, "unit", command)
    rejected = project_tests.run_after_approval(live, project, first, command)
    store.reject(first)
    assert project_tests.fetch_result(live, rejected)["status"] == "rejected"
    broken = store.start_when_approved(store.propose(project, "unit", command), "0" * 64, live.base_url)
    project_tests.start_runs(store.approve(first))
    out = project_tests.fetch_result(live, broken)
    assert out["status"] == "error" and "could not start" in out["error"]
    with pytest.raises(IssueAPIError):
        project_tests.fetch_result(live, "unknown")


def test_an_approved_test_that_never_started_says_so(repo, monkeypatch):
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    proposal = store.propose(project, "unit", project_tests.make_command(project, COMMAND))
    request_id = store.start_when_approved(proposal, "0" * 64, "http://127.0.0.1:1")
    store.approve(proposal)
    assert store.waiting(request_id) == {"status": "queued"}
    monkeypatch.setattr(project_tests, "START_LIMIT_S", -1)
    assert store.waiting(request_id)["status"] == "error"


def test_ignored_files_are_copied_only_when_approved(repo, live, no_submit, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    (repo / ".gitignore").write_text("data/\n.env\n", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "catalogue.json").write_text("[]", encoding="utf-8")
    (repo / ".env").write_text("KEY=1", encoding="utf-8")
    (repo / "test_shop.py").write_text(
        "from pathlib import Path\ndef test_data(): assert Path('data/catalogue.json').is_file()\n", encoding="utf-8")
    project, store, asked = project_tests.find_project(str(repo)), project_tests.TestStore(), []
    server, args = build_server(), {"cwd": str(repo), "name": "unit"}
    for extra in ({"command": COMMAND}, {"include": ["data"]}, {"command": COMMAND}, {}):
        assert _payload(_call(server, "start_tests", {**args, **extra}, answer(True, asked))[1])["status"] == "queued"
    assert len(asked) == 2 and "data" in asked[1]
    assert [sent[2].include for sent in no_submit] == [(), ("data",), ("data",), ("data",)]
    for path, text in ((".env", "protected"), ("../x", "invalid|protected"), ("missing", "not found")):
        with pytest.raises(project_tests.TestCommandError, match=text):
            project_tests.make_command(project, COMMAND, include=[path])
    sent = project_tests.submit(live, project, "unit", store.tests(project)["unit"])
    local_runner.serve(live.base_url, idle_exit_s=0.5, settings=RunnerSettings(idle_poll_s=0.1))
    assert project_tests.fetch_result(live, sent["request_id"])["status"] == "succeeded"


def test_a_wrapper_does_not_hide_the_pytest_counts():
    from balancer.test_summary import headline, summarize
    output = ("PASS lint\n      === short test summary info ===\n      FAILED tests/test_a.py::test_x\n"
              "      == 126 failed, 1599 passed, 22 deselected, 1 warning in 568.00s (0:09:28) ===\n"
              "      Traceback (most recent call last):\n1 failed: test-db.py\n")
    out = summarize(output, succeeded=False)
    assert out["summary"].startswith("126 failed, 1599 passed") and "test_x" in out["failures"]
    assert headline({"stdout_tail": output, "exit_code": 1}) == ("126 failed, 1599 passed", ["test_x"])
    two = "=== 3 failed, 1 passed in 2.0s ===\n=== 9 passed in 1.0s ===\n"
    assert summarize(two, succeeded=False)["summary"].startswith("3 failed")


def _serve(live, lane=0):
    return local_runner.serve(live.base_url, idle_exit_s=0.5, settings=RunnerSettings(idle_poll_s=0.1), lane=lane)


def test_only_the_failed_tests_run_again(repo, live, no_submit, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    monkeypatch.setattr(server_module, "ISSUES", live)
    monkeypatch.setattr(server_module, "submit", project_tests.submit)
    folder = repo / "backend" / "tests"
    folder.mkdir(parents=True)
    (repo / "backend" / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    source = ("import pytest\ndef test_ok(): pass\n@pytest.mark.parametrize('x', ['a - b', 'c'])\n"
              "def test_x(x): assert x == 'c'\ndef test_y(): assert {}\n")
    (folder / "test_a.py").write_text(source.format(0), encoding="utf-8")
    project, command = approve(repo, [*COMMAND, "backend/tests"])
    first = project_tests.submit(live, project, "unit", command)["request_id"]
    _serve(live)
    assert project_tests.fetch_result(live, first)["summary"].startswith("2 failed, 2 passed")
    (folder / "test_a.py").write_text(source.format(1), encoding="utf-8")
    args = {"cwd": str(repo), "name": "unit", "only_failed_from": first}
    sent = _payload(_call(build_server(), "start_tests", args)[1])
    assert sent["status"] == "queued" and sent["only_failed"] == 2, sent
    _serve(live)
    out = project_tests.fetch_result(live, sent["request_id"])
    assert out["summary"].startswith("1 failed, 1 passed") and "whole test" in out["scope"], out
    view = live.get_test_request(sent["request_id"])
    assert project_tests.TestStore().names([view["profile"]])[0]["name"] == "unit · failed only"
    again = project_tests.failed_before(live, sent["request_id"], project, "unit", command)
    assert [t.replace("\\", "/") for t in again] == ["backend/tests/test_a.py::test_x[a - b]"]
    for change, text in (({"name": "other"}, "unknown test"), ({"command": [*COMMAND, "-x"]}, "leave out command")):
        assert text in _payload(_call(build_server(), "start_tests", {**args, **change})[1])["error"]


def test_a_command_that_cannot_repeat_failures_says_so(repo):
    python = sys.executable
    def rerun(*argv):
        return local_runner.rerun_arguments(project_tests.TestCommand(argv))
    assert rerun(python, "-m", "pytest", "-q") == ()
    assert rerun(python, "-m", "pytest", "-p", "no:cacheprovider") == ("-p", "cacheprovider")
    assert rerun("cmd.exe", "/c", "python.exe -m app.build && python.exe -m pytest -q") == ()
    for argv in ((python, "scripts/pre-push.py"), ("cmd.exe", "/c", "python -m pytest a && python -m pytest b"),
                 ("cmd.exe", "/c", "python -m pytest -p no:cacheprovider")):
        with pytest.raises(project_tests.TestCommandError, match="whole test"):
            rerun(*argv)


def test_parallel_tests_do_not_wait_for_the_queue(repo, live, monkeypatch):
    started = []
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda _url, lane=0: started.append(lane))
    monkeypatch.setenv("A2A_LINK_PARALLEL_TESTS", "3")
    project, command = approve(repo, COMMAND)
    waiting = project_tests.submit(live, project, "unit", command)["request_id"]
    ids = [project_tests.submit(live, project, "unit", command, parallel=True)["request_id"] for _ in range(2)]
    assert started == [0, 1, 2, 3, 1, 2, 3]
    _serve(live, lane=1)
    assert [project_tests.fetch_result(live, i)["status"] for i in ids] == ["succeeded"] * 2
    assert project_tests.fetch_result(live, waiting)["status"] == "queued"
    assert live.get_test_request(ids[0])["jobs"][0]["runner_id"] == f"local-{project_tests.PLATFORM}-p1"


def test_an_agent_can_cancel_its_tests(repo, live, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    monkeypatch.setattr(server_module, "ISSUES", live)
    project, store = project_tests.find_project(str(repo)), project_tests.TestStore()
    command = project_tests.make_command(project, COMMAND)
    asked = project_tests.run_after_approval(live, project, store.propose(project, "unit", command), command)
    assert _payload(_call(build_server(), "cancel_tests", {"request_id": asked})[1])["status"] == "cancelled"
    assert store.pending() == {}
    store.approve(store.propose(project, "unit", command))
    queued = project_tests.submit(live, project, "unit", command)["request_id"]
    assert project_tests.cancel(live, queued)["status"] == "cancelled"
    assert _payload(_call(build_server(), "cancel_tests", {"request_id": "nope"})[1])["status"] == "error"


@pytest.mark.skipif(os.name != "nt", reason="wsl.exe exists only on Windows")
def test_wsl_commands_use_the_linux_disk(monkeypatch):
    def start(*argv):
        return local_runner._wsl_start(("C:/Windows/System32/wsl.exe", *argv))
    assert start("-d", "Ubuntu", "--", "python", "-m", "pytest")[1:] == ("-d", "Ubuntu")
    assert start("-e", "true")[1:] == ()  and start("-e", "true")
    assert start("--cd", "/srv", "-e", "true") == () and start("~", "-e", "true") == ()
    assert local_runner._wsl_start(("C:/python.exe", "-m", "pytest")) == ()
    monkeypatch.setenv("A2A_LINK_WSL_DISK", "windows")
    assert start("-e", "true") == ()


def test_a_job_runs_in_several_processes_and_reports_them(repo, live, monkeypatch):
    monkeypatch.setattr(local_runner, "ensure_local_runner", lambda *_: None)
    monkeypatch.setattr(local_runner, "detect_cpu_count", lambda: 4)
    (repo / "test_shop.py").write_text(
        "import os, pytest\n@pytest.mark.parametrize('n', range(8))\n"
        "def test_worker(n): assert os.environ['PYTEST_XDIST_WORKER_COUNT'] == '2'\n", encoding="utf-8")
    project, command = approve(repo, COMMAND)
    sent = project_tests.submit(live, project, "unit", command)
    local_runner.serve(live.base_url, idle_exit_s=0.5, settings=RunnerSettings(idle_poll_s=0.1))
    out = project_tests.fetch_result(live, sent["request_id"])
    assert out["status"] == "succeeded" and out["workers"] == 2, out


@pytest.mark.parametrize("last, counts", [
    ("=== 1 failed, 2 passed, 3 warnings in 3.21s ===", "1 failed, 2 passed"),
    ("999 passed, 8 skipped, 54 warnings in 139.07s (0:02:19)", "999 passed, 8 skipped"),  # pytest -q
    ("      Tests  3 passed (3)", None), ("built in 3s", None)])
def test_the_headline_reads_framed_and_quiet_pytest_output(last, counts):
    from balancer.test_summary import headline
    assert headline({"stdout_tail": f"..F [100%]\n{last}\n"}) == (counts, [])
    assert headline(None) == (None, [])


def test_the_api_lists_names_counts_and_failed_tests(repo, monkeypatch):
    from balancer import repository
    output = ("=== FAILURES ===\n___ test_price ___\nE   assert 1 == 2\ntest_shop.py:3: AssertionError\n"
              "=== short test summary info ===\nFAILED test_shop.py::test_price - assert 1 == 2\n"
              "=== 1 failed, 200 passed, 2 warnings in 3.21s ===\n")
    stamp = "2026-12-23T10:00:00+00:00"
    job = {"job_id": "j", "request_id": "r", "target": "windows", "state": "failed", "created_at": stamp,
           "updated_at": stamp, "result": {"stdout_tail": output, "stderr_tail": "", "error": None}}
    view = {"request_id": "r", "snapshot_sha256": "a" * 64, "profile": "Shop-unit-0123456789ab",
            "targets": ["windows"], "jobs": [job, {**job, "job_id": "q", "state": "queued", "result": None}],
            "state": "running", "created_at": stamp, "updated_at": stamp}
    monkeypatch.setattr(repository, "list_test_requests", lambda *_a, **_k: [view])
    client = TestClient(create_app(str(repo / "db.sqlite")), base_url="http://127.0.0.1",
                        client=("127.0.0.1", 5000))
    with client:
        listed = client.get("/test-requests").json()["requests"][0]
    assert listed["test"] == {"project": None, "name": "Shop-unit", "runs_on": None}
    assert listed["jobs"][0]["summary"] == "1 failed, 200 passed"
    assert listed["jobs"][0]["failed"] == ["test_price"]
    assert listed["jobs"][1]["summary"] is None and listed["jobs"][1]["failed"] == []

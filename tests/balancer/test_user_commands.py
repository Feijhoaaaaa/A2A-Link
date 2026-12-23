"""Commands approved and answered on the dashboard."""
import json
import sys
import time

import pytest
from fastapi.testclient import TestClient

from balancer import tasklog
from balancer.app import create_app

PAGE = {"Sec-Fetch-Site": "same-origin"}
LOGIN = ("import getpass; name = input('Login: '); secret = getpass.getpass('Token: '); "
         "print('signed in', name, len(secret)); raise SystemExit(0 if secret[::-1] == '1-TERCES-kot' else 4)")


@pytest.fixture
def api(tmp_path):
    with TestClient(create_app(str(tmp_path / "c.db"))) as client:
        yield client


def ask(api, code, tmp_path, **extra):
    body = {"argv": [sys.executable, "-c", code], "cwd": str(tmp_path), "reason": "Sign in", **extra}
    reply = api.post("/user-commands", json=body)
    assert reply.status_code == 201, reply.text
    return reply.json()["id"]


def act(api, command, action, **body):
    return api.post(f"/user-commands/{command}/{action}", headers=PAGE, json=body or None)


def until(api, command, check):
    for _ in range(200):
        view = api.get(f"/user-commands/{command}/screen", headers=PAGE).json()
        if check(view):
            return view
        time.sleep(0.05)
    raise AssertionError(view)


def done(view):
    return view["state"] not in ("waiting", "running")


def test_a_typed_secret_reaches_only_the_program(api, tmp_path, caplog):
    command = ask(api, LOGIN, tmp_path)
    assert api.get(f"/user-commands/{command}").json()["status"] == "waiting"
    assert act(api, command, "approve").status_code == 200
    until(api, command, lambda v: "Login:" in v["screen"])
    assert act(api, command, "input", text="octo", key="enter").status_code == 204
    until(api, command, lambda v: "Token:" in v["screen"])
    act(api, command, "input", text="tok-SECRET-1", key="enter")
    view = until(api, command, done)
    assert view["state"] == "succeeded" and "signed in octo 12" in view["screen"]
    result = api.get(f"/user-commands/{command}").json()
    assert result["exit_code"] == 0 and result["output"].startswith("hidden")
    everything = json.dumps([view, result, api.get("/events?once=true").text]) + caplog.text
    everything += "".join(path.read_text(encoding="utf-8", errors="replace")
                          for path in tasklog.home().rglob("*") if path.is_file())
    assert "tok-SECRET-1" not in everything
    assert "octo" not in json.dumps(result) and (tasklog.home() / "user-commands.jsonl").is_file()


def test_output_is_returned_when_nothing_was_typed_unless_private(api, tmp_path):
    for private in (False, True):
        command = ask(api, f"print('version 1.2', {private})", tmp_path, private=private)
        act(api, command, "approve")
        until(api, command, done)
        output = api.get(f"/user-commands/{command}").json()["output"]
        assert ("version 1.2" in output) is not private


def test_only_the_dashboard_can_approve_type_or_look(api, tmp_path):
    command = ask(api, "print(1)", tmp_path)
    for headers in ({}, {"Sec-Fetch-Site": "cross-site"}):
        assert api.post(f"/user-commands/{command}/approve", headers=headers).status_code == 403
        assert api.post(f"/user-commands/{command}/input", headers=headers, json={"text": "x"}).status_code == 403
        assert api.get(f"/user-commands/{command}/screen", headers=headers).status_code == 403
    assert api.get(f"/user-commands/{command}").json()["status"] == "waiting"


def test_a_decision_is_final(api, tmp_path):
    command = ask(api, "print(1)", tmp_path)
    assert act(api, command, "reject").json()["state"] == "rejected"
    assert act(api, command, "approve").status_code == 409
    assert act(api, command, "input", text="x").status_code == 409


def test_stop_ends_a_program_that_waits_for_input(api, tmp_path):
    command = ask(api, "input('Name: ')", tmp_path)
    act(api, command, "approve")
    until(api, command, lambda v: "Name:" in v["screen"])
    assert act(api, command, "stop").json()["state"] == "stopped"
    until(api, command, lambda v: v["exit_code"] is not None)


def test_arrow_keys_reach_the_program(api, tmp_path):
    if sys.platform != "win32":
        pytest.skip("reads the Windows console")
    command = ask(api, "import msvcrt; print('ready'); print([msvcrt.getwch() for _ in range(2)])", tmp_path)
    act(api, command, "approve")
    until(api, command, lambda v: "ready" in v["screen"])
    act(api, command, "input", key="down")
    assert "'P'" in until(api, command, done)["screen"]


@pytest.mark.parametrize(("change", "text"), [
    ({"argv": ["powershell", "-c", "x"]}, "shell"), ({"argv": ["no-such-program-x"]}, "not found"),
    ({"argv": ["git", "a\u202eb"]}, "invisible"), ({"argv": ["git", "a\nb"]}, "invisible"),
    ({"reason": "ok\u200b"}, "invisible"), ({"cwd": "relative"}, "absolute")])
def test_misleading_or_unusable_requests_are_refused(api, tmp_path, change, text):
    reply = api.post("/user-commands", json={"argv": ["git", "status"], "cwd": str(tmp_path), "reason": "r", **change})
    assert reply.status_code == 409 and text in reply.json()["detail"]


def test_a_batch_script_cannot_smuggle_a_second_command(api, tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows batch files")
    (tmp_path / "tool.cmd").write_text("@echo got %1\n")
    body = {"cwd": str(tmp_path), "reason": "r"}
    assert api.post("/user-commands", json={**body, "argv": ["./tool.cmd", "a&whoami"]}).status_code == 409
    command = api.post("/user-commands", json={**body, "argv": ["./tool.cmd", "fine"]}).json()["id"]
    act(api, command, "approve")
    assert "got fine" in until(api, command, done)["screen"]


def test_an_invalid_input_body_is_not_echoed(api, tmp_path):
    command = ask(api, "print(1)", tmp_path)
    reply = act(api, command, "input", text=["tok-SECRET-2"])
    assert reply.status_code == 422 and "SECRET" not in reply.text


def test_repeated_requests_do_not_pile_up(api, tmp_path):
    assert ask(api, "print(1)", tmp_path) == ask(api, "print(1)", tmp_path)
    for n in range(2, 6):
        ask(api, f"print({n})", tmp_path)
    body = {"argv": [sys.executable, "-c", "print(9)"], "cwd": str(tmp_path), "reason": "r"}
    assert api.post("/user-commands", json=body).status_code == 409


def test_an_inherited_token_does_not_block_signing_in(monkeypatch):
    from balancer.user_commands import _environment
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "A2A_LINK_X", "CLAUDE_X"):
        monkeypatch.setenv(name, "x")
    assert not {"GITHUB_TOKEN", "GH_TOKEN", "A2A_LINK_X", "CLAUDE_X"} & set(_environment(["gh", "auth", "login"]))
    assert "GITHUB_TOKEN" in _environment(["gh", "pr", "create"])


def test_success_lines_are_not_taken_for_passing_tests(api, tmp_path):
    command = ask(api, "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\u2713 Logged in'); print('PASS ok')", tmp_path)
    act(api, command, "approve")
    until(api, command, done)
    output = api.get(f"/user-commands/{command}").json()["output"]
    assert "Logged in" in output and "PASS ok" in output


def test_a_repeated_request_can_only_make_the_output_more_private(api, tmp_path):
    command = ask(api, "print('token-x')", tmp_path)
    assert ask(api, "print('token-x')", tmp_path, private=True) == command
    assert ask(api, "print('token-x')", tmp_path) == command
    act(api, command, "approve", private=False)
    until(api, command, done)
    assert "token-x" not in api.get(f"/user-commands/{command}").text


def test_the_user_can_hide_the_output_when_approving(api, tmp_path):
    command = ask(api, "print('token-y')", tmp_path)
    assert act(api, command, "approve", private=True).json()["private"] is True
    until(api, command, done)
    assert "token-y" not in api.get(f"/user-commands/{command}").text


def test_the_page_says_who_sees_the_output(api):
    page = api.get("/dashboard").text
    assert "Hide the output from the agent" in page and "The agent will see only the exit code" in page

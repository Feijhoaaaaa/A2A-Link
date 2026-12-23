"""Ending the A2A Link process from outside."""
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from balancer.cli import main

ROOT = Path(__file__).resolve().parents[2]
SERVER = """
import sys, uvicorn
from balancer.app import create_app
from balancer.serving import local_server
app, port = create_app(sys.argv[1]), int(sys.argv[2])
if sys.argv[3] == "new":
    local_server(app, port=port, log_config=None).run()
else:  # like a version without a working stop button
    uvicorn.run(app, port=port, log_config=None)
"""


@pytest.fixture
def port(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        number = probe.getsockname()[1]
    monkeypatch.setenv("A2A_LINK_BALANCER_URL", f"http://127.0.0.1:{number}")
    return number


@pytest.fixture
def start(tmp_path, port):
    started = []

    def run(argv):
        process = subprocess.Popen([sys.executable, *argv], cwd=ROOT)
        started.append(process)
        for _ in range(200):
            try:
                httpx.get(f"http://127.0.0.1:{port}/", timeout=1)
                return process
            except httpx.HTTPError:
                time.sleep(0.1)
        raise AssertionError("server did not start")
    yield run
    for process in started:
        process.kill()
        process.wait(10)


def stop():
    return CliRunner().invoke(main, ["stop"])


def server(tmp_path, port, kind, marker):
    return ["-c", SERVER, str(tmp_path / "s.db"), str(port), kind, marker]


def test_nothing_running_says_not_found(port):
    result = stop()
    assert result.exit_code == 0 and "not found" in result.output


def test_a_current_server_stops_cleanly(tmp_path, port, start):
    process = start(server(tmp_path, port, "new", "x"))
    assert "A2A Link: stopped" in stop().output
    assert process.wait(10) == 0
    assert "not found" in stop().output


@pytest.mark.skipif(sys.platform != "win32", reason="uses Windows process tools")
def test_a_server_that_cannot_stop_itself_is_killed(tmp_path, port, start):
    process = start(server(tmp_path, port, "old", "balancer.app"))
    assert "killed process" in stop().output
    process.wait(10)


@pytest.mark.skipif(sys.platform != "win32", reason="uses Windows process tools")
def test_an_unrelated_program_on_the_port_is_left_alone(port, start):
    process = start(["-m", "http.server", str(port), "--bind", "127.0.0.1"])
    assert "not found" in stop().output
    assert process.poll() is None


def test_start_runs_in_the_background_and_reuses_a_running_server(tmp_path, port, monkeypatch):
    monkeypatch.setenv("A2A_LINK_DB", str(tmp_path / "started.db"))
    try:
        first = CliRunner().invoke(main, ["start"])
        assert first.exit_code == 0 and f"started at http://127.0.0.1:{port}/" in first.output, first.output
        assert "already running" in CliRunner().invoke(main, ["start"]).output
        assert (tmp_path / "started.db").is_file()
        # Programs still get a working terminal although the server has no window.
        page = {"Sec-Fetch-Site": "same-origin"}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
            command = client.post("/user-commands", json={"argv": [sys.executable, "-c", "print('from pty')"],
                                                          "cwd": str(tmp_path), "reason": "r"}).json()["id"]
            client.post(f"/user-commands/{command}/approve", headers=page).raise_for_status()
            for _ in range(100):
                result = client.get(f"/user-commands/{command}").json()
                if result["status"] not in ("waiting", "running"):
                    break
                time.sleep(0.1)
        assert result["status"] == "succeeded" and "from pty" in result["output"], result
    finally:
        stopped = stop()
    assert "A2A Link: stopped" in stopped.output


def test_start_reports_a_port_used_by_another_program(tmp_path, port, start, monkeypatch):
    monkeypatch.setenv("A2A_LINK_DB", str(tmp_path / "x.db"))
    start(["-m", "http.server", str(port), "--bind", "127.0.0.1"])
    result = CliRunner().invoke(main, ["start"])
    assert result.exit_code and "did not start" in result.output


def test_the_database_can_be_set_in_the_settings_file(monkeypatch):
    from balancer import settings, tasklog
    monkeypatch.delenv("A2A_LINK_DB", raising=False)
    assert settings.database() == "a2a_link.db"
    (tasklog.home() / "balancer.json").write_text('{"database": "C:/data/tasks.db"}', encoding="utf-8")
    assert settings.database() == "C:/data/tasks.db"
    monkeypatch.setenv("A2A_LINK_DB", "other.db")
    assert settings.database() == "other.db"


def test_help_works_when_the_output_cannot_show_polish_letters():
    import os
    result = subprocess.run([sys.executable, "-m", "balancer.cli", "--help"], cwd=ROOT, capture_output=True,
                            env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"})
    assert result.returncode == 0 and b"start" in result.stdout, result.stderr

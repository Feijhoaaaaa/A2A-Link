"""Stopping the server from the dashboard."""
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from balancer.app import create_app
from balancer.serving import local_server


@pytest.fixture
def running(tmp_path):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = local_server(create_app(str(tmp_path / "s.db")), log_config=None)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield url, thread
    server.should_exit = True
    thread.join(10)


def test_shutdown_ends_the_server_even_with_an_open_dashboard(running):
    url, thread = running
    with httpx.stream("GET", f"{url}/events", timeout=10) as stream:
        lines = stream.iter_lines()
        assert next(lines).startswith("data:")
        reply = httpx.post(f"{url}/shutdown", headers={"Origin": url})
        assert reply.status_code == 202
        thread.join(8)
        assert not thread.is_alive()
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"{url}/projects")


def test_agents_waiting_for_results_do_not_cause_errors_on_shutdown(running, caplog):
    url, thread = running
    replies = []
    waiting = [threading.Thread(target=lambda: replies.append(
        httpx.get(f"{url}/test-deliveries?wait_s=20&limit=10", timeout=30))) for _ in range(3)]
    for wait in waiting:
        wait.start()
    with httpx.stream("GET", f"{url}/events", timeout=10) as stream:
        next(stream.iter_lines())
        time.sleep(1)
        assert replies == []
        assert httpx.post(f"{url}/shutdown").status_code == 202
        for wait in [*waiting, thread]:
            wait.join(8)
            assert not wait.is_alive()
    assert [(reply.status_code, reply.json()) for reply in replies] == [(200, {"deliveries": []})] * 3
    assert [record.getMessage() for record in caplog.records if record.levelname == "ERROR"] == []


def test_other_websites_and_get_requests_cannot_stop_it(running):
    url, thread = running
    assert httpx.post(f"{url}/shutdown", headers={"Origin": "https://evil.example"}).status_code == 403
    assert httpx.get(f"{url}/shutdown").status_code == 405
    assert httpx.get(f"{url}/projects").status_code == 200 and thread.is_alive()


def test_a_server_started_another_way_says_it_cannot_stop(tmp_path):
    reply = TestClient(create_app(str(tmp_path / "t.db"))).post("/shutdown")
    assert reply.status_code == 409


def test_the_dashboard_asks_before_stopping(tmp_path):
    page = TestClient(create_app(str(tmp_path / "t.db"))).get("/dashboard").text
    assert page.count('"/shutdown"') == 1
    handler = page.split('$("stopConfirm").onclick')[1].split("es.onopen")[0]
    assert '"/shutdown"' in handler and "Stop A2A Link?" in page

"""Start the local A2A Link server in the background, independent of the terminal."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from balancer import settings
from balancer.stopper import _answers
from balancer.tasklog import home

PROJECT = Path(__file__).resolve().parents[1]
START_TIMEOUT_S = 30


class StartError(RuntimeError):
    pass


def _program() -> str:
    """"A2A Link.exe" on Windows, so Task Manager shows its name; otherwise this Python."""
    if sys.platform == "win32":
        try:
            from balancer.windows_app import ensure_app
            return str(ensure_app())
        except Exception:  # only the name in Task Manager depends on it
            pass
    return sys.executable


def start_server(address: str) -> bool:
    """Start the server and wait until it answers. False when it was already running."""
    url = httpx.URL(address)
    if url.scheme != "http" or url.host not in ("127.0.0.1", "localhost"):
        raise StartError("only a server on this computer can be started")
    address = address.rstrip("/")
    if _answers(address):
        return False
    home().mkdir(parents=True, exist_ok=True)
    log = home() / "server.log"
    argv = [_program(), "-m", "balancer.app", str(url.port or 80)]
    env = {**os.environ, "A2A_LINK_DB": str(PROJECT / settings.database())}
    with open(log, "wb") as output:
        options = {"cwd": PROJECT, "env": env, "stdin": subprocess.DEVNULL, "stdout": output, "stderr": output}
        if sys.platform != "win32":
            process = subprocess.Popen(argv, start_new_session=True, **options)
        else:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            try:  # outlive the terminal or chat that started it
                process = subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
            except OSError:
                process = subprocess.Popen(argv, creationflags=flags, **options)
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        if _answers(address):
            return True
        if process.poll() is not None:
            break
        time.sleep(0.2)
    tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:])
    raise StartError(f"the server did not start. Log: {log}\n{tail}")

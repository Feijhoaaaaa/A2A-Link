"""Stop the local A2A Link server from outside, also when it hangs or is an older version."""
from __future__ import annotations

import subprocess
import sys
import time

import httpx


class StopError(RuntimeError):
    pass


def _listener(port: int) -> int | None:
    """PID of the program that listens on this loopback port (Windows)."""
    if sys.platform != "win32":
        return None
    table = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace").stdout
    for line in table.splitlines():
        cells = line.split()
        # The state column is translated by Windows; a listener is the row with remote port 0.
        if (len(cells) >= 5 and cells[2].endswith(":0") and cells[-1].isdigit()
                and cells[1] in (f"127.0.0.1:{port}", f"0.0.0.0:{port}")):
            return int(cells[-1])
    return None


def _command_line(pid: int) -> str:
    query = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", query],
                          capture_output=True, text=True, errors="replace").stdout.strip()


def _answers(address: str) -> bool:
    try:
        info = httpx.get(f"{address}/openapi.json", timeout=3).json().get("info", {})
        return info.get("title") == "A2A_Link balancer"
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def _gone(address: str, port: int, wait_s: float) -> bool:
    deadline = time.monotonic() + wait_s
    while _listener(port) or _answers(address):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def stop_server(address: str) -> str | None:
    """How the server was stopped, or None when no A2A Link server was found."""
    url = httpx.URL(address)
    if url.host not in ("127.0.0.1", "localhost"):
        raise StopError("only a server on this computer can be stopped")
    address, port = address.rstrip("/"), url.port or 80
    if _answers(address):
        try:
            if httpx.post(f"{address}/shutdown", timeout=5).status_code == 202 and _gone(address, port, 6):
                return "stopped"
        except httpx.HTTPError:
            pass
    pid = _listener(port)
    if pid is None:
        if _answers(address):
            raise StopError("the server does not stop; end its process yourself")
        return None
    command = _command_line(pid)
    if "balancer.app" not in command:
        if "mcp_server" in command:  # killing it would also break that agent's chat
            raise StopError(f"the server runs inside an agent's chat (process {pid}); close that chat")
        return None
    done = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, text=True, errors="replace")
    if not _gone(address, port, 5):
        raise StopError(f"could not end process {pid}: {(done.stderr or done.stdout).strip()}")
    return f"killed process {pid}"

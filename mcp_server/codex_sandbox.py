"""Works around openai/codex#62397, where the desktop app breaks the sandbox of `codex exec`.

The desktop app and the CLI share one record of the sandbox firewall settings. When the app
stored its proxy ports there, `codex exec` expects none, tries to set up the firewall again and
is refused, because the app owns the sandbox accounts. No command can then start. Passing the
stored ports makes both sides agree, so the sandbox stays on and the firewall is not changed.
Remove this module when the Codex issue is fixed.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

PORTS_ENV = "CODEX_WINDOWS_SANDBOX_PROXY_PORTS"
# The ports the desktop app uses. Others are not passed on: they would open an unknown local service.
KNOWN_PORTS = frozenset({3128, 8081})
_NOT_STARTED = "Failed to create unified exec process"


def proxy_ports_env(env: Mapping[str, str]) -> dict[str, str]:
    """The variable a Codex child needs, or {} when nothing has to be passed."""
    if sys.platform != "win32" or env.get(PORTS_ENV):
        return {}
    home = Path(env.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        marker = json.loads((home / ".sandbox" / "setup_marker.json").read_text(encoding="utf-8-sig"))
        ports, local_binding = marker["proxy_ports"], marker["allow_local_binding"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    # Local binding would also need a flag that opens all of localhost, so leave that to the user.
    if local_binding is not False or not isinstance(ports, list) or not ports:
        return {}
    if not all(type(port) is int and port in KNOWN_PORTS for port in ports):
        return {}
    return {PORTS_ENV: ",".join(map(str, ports))}


class BlockedCommands:
    """Tells whether the sandbox kept every command of a Codex run from starting."""

    def __init__(self) -> None:
        self.reason: str | None = None
        self._worked = False

    def observe(self, event: object) -> None:
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or event.get("type") != "item.completed":
            return
        if item.get("type") == "file_change":
            self._worked = self._worked or item.get("status") != "failed"
        elif item.get("type") == "command_execution":
            output = str(item.get("aggregated_output") or "").strip()
            if item.get("exit_code") in (None, -1) and output.startswith(_NOT_STARTED):
                self.reason = self.reason or output.splitlines()[0][:300]
            else:
                self._worked = True

    def error(self) -> str | None:
        if self.reason is None or self._worked:
            return None
        return (f"Codex could not start any command, so the task was not carried out. {self.reason}\n"
                "This is a fault of the Codex sandbox on this computer, not of the task. Do not retry "
                "unchanged; see 'Codex cannot start commands on Windows' in the A2A Link README.")

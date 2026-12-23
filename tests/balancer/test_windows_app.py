import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32" or sys.prefix == sys.base_prefix,
                                reason="needs Windows and a virtual environment")


def test_named_app_has_its_own_description_icon_and_environment(tmp_path):
    import win32api
    import win32gui
    from balancer.windows_app import ensure_app
    shutil.copy(Path(sys.prefix) / "pyvenv.cfg", tmp_path)
    exe = ensure_app(tmp_path)
    assert exe.name == "A2A Link.exe" and [p.name for p in exe.parent.glob("*.exe")] == [exe.name]
    lang, page = win32api.GetFileVersionInfo(str(exe), r"\VarFileInfo\Translation")[0]
    strings = rf"\StringFileInfo\{lang:04X}{page:04X}"
    assert win32api.GetFileVersionInfo(str(exe), strings + r"\FileDescription") == "A2A Link"
    assert win32api.GetFileVersionInfo(str(exe), strings + r"\FileVersion")
    assert win32gui.ExtractIconEx(str(exe), -1) == 1
    out = subprocess.run([str(exe), "-c", "import sys, ssl, sqlite3; print(sys.prefix); print(sys.executable)"],
                         capture_output=True, text=True, timeout=60, check=True).stdout.splitlines()
    assert [Path(p) for p in out] == [tmp_path, exe]
    built = exe.stat().st_mtime_ns
    assert ensure_app(tmp_path).stat().st_mtime_ns == built

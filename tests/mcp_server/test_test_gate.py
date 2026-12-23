"""The hook that sends whole test suites to A2A Link."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_server import project_tests, test_gate

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("command", [
    "pytest", "pytest -q", "rtk pytest -q", "python -m pytest -q -n 8", "py -3 -m pytest",
    ".venv/Scripts/python -m pytest -q -p no:cacheprovider 2>&1 | tail -5",
    r"& .venv\Scripts\python.exe -m pytest -q", r"C:\app\.venv\Scripts\pytest.exe",
    "pytest tests/balancer", "pytest tests/test_a.py tests/other", "pytest tests/*.py",
    "pytest a.py b.py c.py d.py", "cd sub && pytest", "FOO=1 timeout 600 pytest -q > out.txt",
    "git status; pytest -q & pytest tests/x.py", "echo hi\npytest", "pytest \\\n  -q",
    "pytest -m slow", "(pytest -q)", "uv run pytest",
])
def test_whole_suites_are_recognised(command):
    assert test_gate.broad_test_folder(command, "/work")


@pytest.mark.parametrize("command", [
    "ls", "pytest tests/test_a.py", "pytest tests/test_a.py::test_b -q", "pytest -q -k name", "pytest --lf",
    "pytest -p no:cacheprovider --tb short a.py b.py c.py", "pytest --collect-only -q", "pytest --version",
    'git commit -m "run pytest -q"', "grep -rn pytest .", "pip install pytest", "python -c 'import pytest'",
    "python script.py -m pytest", "cat > notes.md <<'E'\npytest -q\nE\nls", "$x = @'\npytest\n'@\nls",
    "for t in a.py b.py; do pytest $t; done", "A2A_LINK_DIRECT_TESTS=1 pytest -q",
    "$env:A2A_LINK_DIRECT_TESTS='1'; pytest -q", 'echo "unbalanced',
])
def test_other_commands_pass(command):
    assert test_gate.broad_test_folder(command, "/work") is None


def test_the_folder_follows_cd(tmp_path):
    found = test_gate.broad_test_folder("cd sub && pytest", str(tmp_path))
    assert Path(found) == tmp_path / "sub"


def run_hook(cwd, command, **env):
    done = subprocess.run([sys.executable, "-P", "-m", "mcp_server.test_gate"], cwd=cwd, capture_output=True,
                          input=json.dumps({"cwd": str(cwd), "tool_input": {"command": command}}).encode(),
                          env={**os.environ, "PYTHONPATH": str(ROOT), **env}, timeout=60)
    assert done.returncode == 0
    return done.stdout.decode()


def test_only_projects_with_an_approved_test_are_gated(tmp_path, monkeypatch):
    monkeypatch.delenv("A2A_LINK_DELEGATION_DEPTH", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert run_hook(tmp_path, "pytest -q") == ""
    project, store = project_tests.find_project(str(tmp_path)), project_tests.TestStore()
    store.approve(store.propose(project, "unit", project_tests.make_command(project, [sys.executable])))
    answer = json.loads(run_hook(tmp_path, "pytest -q"))["hookSpecificOutput"]
    assert answer["permissionDecision"] == "deny" and "unit" in answer["permissionDecisionReason"]
    assert run_hook(tmp_path, "pytest test_a.py") == ""
    assert run_hook(tmp_path, "pytest -q", A2A_LINK_DELEGATION_DEPTH="1") == ""


def test_a_broken_event_lets_the_command_run(tmp_path):
    done = subprocess.run([sys.executable, "-P", "-m", "mcp_server.test_gate"], cwd=tmp_path, input=b"not json",
                          env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, timeout=60)
    assert done.returncode == 0 and done.stdout == b"" and b"skipped" in done.stderr

"""Claude Code PreToolUse hook: send whole pytest suites to the background tests of A2A Link.

It only acts in projects with an approved test. Single files, node IDs and -k stay direct.
Any doubt or error lets the command run: this is a reminder, not a security boundary.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

MAX_FILES = 3
DIRECT = "A2A_LINK_DIRECT_TESTS"  # deliberate way out, e.g. when A2A Link cannot run the tests

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?^\s*\2[ \t]*$", re.S | re.M)
_HERE_STRING = re.compile(r"@(['\"])\r?\n.*?^\1@", re.S | re.M)
_REDIRECT = re.compile(r"(?<![\w-])[\d*&]?>{1,2}\s*(?:&\d|[^\s;&|]+)")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_PYTHON = re.compile(r"(?:python|pypy)[\d.]*|py")
_PYTEST = ("pytest", "py.test")
_WRAPPERS = {"rtk", "proxy", "bypass", "&", "time", "nohup", "env", "uv", "poetry", "run", "exec",
             "timeout", "do", "then", "else", "if", "!", "{"}
_CD = {"cd", "pushd", "set-location", "sl"}
_WITH_VALUE = {"-p", "-n", "-m", "-c", "-o", "-W", "-r", "--basetemp", "--tb", "--maxfail", "--rootdir", "--ignore",
               "--ignore-glob", "--deselect", "--durations", "--junitxml", "--dist", "--color", "--confcutdir",
               "--import-mode", "--log-level", "--cov-report", "--timeout", "--maxprocesses"}
_NARROW = {"-k", "--lf", "--last-failed", "--ff", "--sw", "--stepwise", "--co", "--collect-only", "--version",
           "-V", "-h", "--help", "--fixtures", "--markers"}


def _program(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe")


def _segments(command: str):
    """The simple commands of a Bash or PowerShell line, as lists of words."""
    text = _HERE_STRING.sub("''", _HEREDOC.sub(r"\3", command))
    text = _REDIRECT.sub(" ", re.sub(r"[\\`]\r?\n", " ", text)).replace("\r", "")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace, lexer.whitespace_split = " \t", True
    lexer.escape = lexer.commenters = ""  # keep Windows paths; '#' may be part of a word
    words: list[str] = []
    for token in lexer:
        if token and not token.strip(";&|()\n"):
            yield words
            words = []
        else:
            words.append(token)
    yield words


def _pytest_args(words: list[str]) -> list[str] | None:
    """What follows pytest when this command runs it, else None."""
    while words and (words[0] in _WRAPPERS or _ASSIGNMENT.match(words[0]) or re.fullmatch(r"\d+[smh]?", words[0])):
        words = words[1:]
    if not words:
        return None
    if _program(words[0]) in _PYTEST:
        return words[1:]
    if _PYTHON.fullmatch(_program(words[0])):
        for index, word in enumerate(words[1:-1], 1):
            if word == "-m":
                return words[index + 2:] if words[index + 1] in _PYTEST else None
            if not word.startswith("-"):
                return None
    return None


def _is_broad(args: list[str]) -> bool:
    targets, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg.split("=", 1)[0] in _NARROW or re.match(r"-k.", arg):
            return False
        elif arg in _WITH_VALUE:
            skip = True
        elif not arg.startswith("-"):
            targets.append(arg)
    if any("$" in target for target in targets):
        return False  # unknown until the shell expands it
    files = [t for t in targets if "::" in t or (t.endswith(".py") and "*" not in t)]
    return len(files) < len(targets) or not targets or len(files) > MAX_FILES


def _enter(folder: str, target: str) -> str:
    if os.name == "nt" and (drive := re.match(r"/([A-Za-z])(/|$)", target)):  # Git Bash path
        target = f"{drive[1]}:/{target[3:]}"
    return os.path.join(folder, os.path.expanduser(target))


def broad_test_folder(command: str, cwd: str) -> str | None:
    """The folder in which this command would run a whole pytest suite, or None."""
    if "pytest" not in command and "py.test" not in command or DIRECT in command:
        return None
    for words in _segments(command):
        if words and words[0].lower() in _CD:
            targets = [w for w in words[1:] if not w.startswith("-")]
            if targets:
                cwd = _enter(cwd, targets[0])
        elif (args := _pytest_args(words)) is not None and _is_broad(args):
            return cwd
    return None


def decide(event: dict) -> dict | None:
    if os.environ.get("A2A_LINK_DELEGATION_DEPTH"):  # a delegated agent may not have the tools
        return None
    command = (event.get("tool_input") or {}).get("command") or ""
    folder = broad_test_folder(command, event.get("cwd") or os.getcwd())
    if folder is None:
        return None
    from mcp_server.project_tests import TestStore, find_project
    names = list(TestStore().tests(find_project(folder)))
    if not names:
        return None
    reason = (f"This project runs whole test suites through A2A Link. Approved tests: {', '.join(names)}. "
              f"Call the a2a-link tool start_tests(cwd={Path(folder).as_posix()!r}, name=...), then run its "
              "`wait` command in the background, or call get_test_result. "
              f"Up to {MAX_FILES} test files, a node ID or -k may run directly. "
              f"Only if A2A Link cannot run the tests: set {DIRECT}=1 in the command and tell the user why.")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def main() -> int:
    try:
        answer = decide(json.loads(sys.stdin.buffer.read().decode("utf-8")))
    except Exception as exc:  # a broken gate must not stop the agent's work
        print(f"A2A Link test gate skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if answer:
        print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

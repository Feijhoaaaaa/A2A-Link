"""Condense test output for agents: counts and failures, never the passing lines."""
import re

MAX_CHARS = 6000
MAX_FAILURES = 10
MAX_BLOCK_LINES = 14

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_COUNTS = re.compile(r"\b\d+ (?:passed|failed|failures?|errors?|skipped|tests?)\b|^\s*test result:|^Ran \d+ tests?"
                     r"|^\s*(?:tests?|pass|fail)\s+\d+\s*$|\d+% tests passed", re.I)
_PASSING = re.compile(
    r"^\s*(?:[✓✔√]|ok\s+\d+\b|PASS(?:ED)?\b)"          # vitest, jest, TAP
    r"|\sPASSED(?:\s+\[\s*\d+%\])?\s*$|\s\.\.\. ok\s*$"  # pytest -v, cargo, unittest -v
    r"|^\[gw\d+\].*\bPASSED\b|^\s*\d+/\d+ Test\s.*\sPassed\s"  # xdist, ctest
    r"|^[.sxX]+\s*(?:\[\s*\d+%\])?\s*$|^\S+\.py [.sxX]+\s*(?:\[\s*\d+%\])?\s*$"  # pytest progress
    r"|^bringing up nodes|^\s*$")
_RULE = re.compile(r"^=+ (.+?) =+$")
_BLOCK = re.compile(r"^_{3,} (.+?) _{3,}$")
_PYTEST_TOTALS = re.compile(r"^(?:=+ )?(\d+ \w+(?:, \d+ \w+)*) in \d[\d.]*s\b", re.M)
_LOCATION = re.compile(r"^\S.*:\d+: ")


def clean(text: str) -> str:
    """Drop colour codes and keep only the final state of redrawn progress lines."""
    text = _ANSI.sub("", text).replace("\r\n", "\n")
    return "\n".join(line.rsplit("\r", 1)[-1].rstrip() for line in text.split("\n"))


def _unindented(text: str) -> str:
    """Pytest output that a wrapper script printed with a margin, without that margin."""
    margin = re.search(r"^([ \t]+)=+ .+ =+$", text, re.M)
    return re.sub(rf"^{re.escape(margin[1])}", "", text, flags=re.M) if margin else text


def _totals(text: str, succeeded: bool) -> str | None:
    """Pytest's own last count; after a failure, the last one that has failures.

    A wrapper can print its own line below it, such as "1 failed: test-db.py".
    """
    found = _PYTEST_TOTALS.findall(text)
    bad = [] if succeeded else [row for row in found if re.search(r"\d+ (?:failed|errors?)\b", row)]
    return (bad or found or [None])[-1]


def without_passing(text: str) -> str:
    return "\n".join(line for line in clean(text).split("\n") if not _PASSING.search(line))


def _clip(text: str, limit: int, *, keep_end: bool = False) -> str:
    if len(text) <= limit:
        return text
    return "[…]\n" + text[-limit:] if keep_end else text[:limit].rstrip() + "\n[…]"


def _pytest_failures(lines: list[str]) -> str | None:
    names = [line for line in lines if re.match(r"^(?:FAILED|ERROR) \S", line)]
    blocks, name, body, active = [], None, [], False
    for line in [*lines, "=== end ==="]:
        rule, block = _RULE.match(line), _BLOCK.match(line)
        if (rule or block) and name is not None:
            # The assertion and its place in the code; the source listing is noise here.
            keep = [row for row in body if row.startswith("E  ") or _LOCATION.match(row)]
            if keep:
                extra = len(keep) - MAX_BLOCK_LINES
                if extra > 0:
                    keep = [*keep[:MAX_BLOCK_LINES - 2], f"[… {extra} more lines]", *keep[-2:]]
                blocks.append(f"{name}\n  " + "\n  ".join(keep))
            name = None
        if rule:
            active = rule[1] in ("FAILURES", "ERRORS")
        elif block and active:
            name, body = block[1], []
        elif name is not None:
            body.append(line)
    if not names and not blocks:
        return None
    parts = blocks[:MAX_FAILURES] or names[:MAX_FAILURES]
    shown = len(parts)
    total = max(len(names), len(blocks))
    if total > shown:
        rest = [row.split(" - ")[0] for row in names[shown:shown + 30]] if len(names) == total else []
        parts.append(f"[… {total - shown} more failures]" + "".join("\n  " + row for row in rest))
    return "\n".join(parts)


def summarize(stdout: str, stderr: str = "", *, succeeded: bool, error: str | None = None) -> dict:
    """``{"summary": counts, "failures": text}``; ``failures`` is absent when everything passed."""
    lines = _unindented(clean(stdout)).split("\n")
    err = _unindented(clean(stderr)).split("\n")
    counts = next((line for text in (lines, err) if (total := _totals("\n".join(text), succeeded))
                   for line in reversed(text) if total in line), "") or next((line for line in [*reversed(lines), *reversed(err)] if _COUNTS.search(line)), "")
    rule = _RULE.match(counts)
    out = {"summary": (rule[1] if rule else counts.strip())[:300]
           or ("passed (no counts reported)" if succeeded else "failed before reporting any counts")}
    if succeeded:
        return out
    detail = _pytest_failures(lines)
    if detail is not None:
        detail = _clip(detail, MAX_CHARS)
    else:
        rest = [text for text in (without_passing(stdout), without_passing(stderr)) if text]
        detail = "\n".join(_clip(text, MAX_CHARS // len(rest), keep_end=True) for text in rest)
    failures = "\n".join(part for part in (error and _clip(error, 1000), detail) if part)
    return {**out, "failures": failures or "no output"}


_FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) ([^\[\]]+?\.py(?:::[^\[\]]+?(?:\[.*?\])?)?)(?= - |$)", re.M)


def failed_tests(text: str) -> tuple[list[str], int]:
    """Node IDs from pytest's closing list, and how many failures pytest counted."""
    text = _unindented(clean(text))
    counted = sum(int(n) for n in re.findall(r"(\d+) (?:failed|errors?)\b", _totals(text, False) or ""))
    rows = _FAILED_TEST.findall(text)
    return list(dict.fromkeys(rows)), counted if len(rows) < counted else len(rows)


def headline(result: dict | None) -> tuple[str | None, list[str]]:
    """One line for a list: the counts, and the names of failed tests."""
    text = "\n".join(_unindented(clean((result or {}).get(name) or "")) for name in ("stdout_tail", "stderr_tail"))
    total = _totals(text, (result or {}).get("exit_code") == 0)  # framed by "=" unless pytest runs with -q
    counts = re.sub(r",? \d+ (?:warnings?|deselected)", "", total) if total else None
    names = re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M)
    return counts, list(dict.fromkeys(name.rsplit("::", 1)[-1] for name in names))[:MAX_FAILURES]

import subprocess
import sys

from balancer.test_summary import MAX_CHARS, summarize, without_passing


def run_pytest(tmp_path, source, *args):
    (tmp_path / "test_sample.py").write_text(source, encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)
    return summarize(done.stdout, done.stderr, succeeded=done.returncode == 0)


def test_real_pytest_output_keeps_only_counts_and_failures(tmp_path):
    source = ("import pytest\n@pytest.mark.parametrize('n', range(300))\ndef test_ok(n): pass\n"
              "def test_bad():\n    left = 1\n    assert left == 2, 'the reason'\n")
    out = run_pytest(tmp_path, source, "-v")
    assert "1 failed, 300 passed" in out["summary"]
    assert "test_bad" in out["failures"] and "the reason" in out["failures"]
    assert "test_sample.py:6: AssertionError" in out["failures"]
    assert "test_ok" not in out["failures"] and "PASSED" not in out["failures"]
    assert len(str(out)) < 500


def test_passing_run_is_one_line(tmp_path):
    out = run_pytest(tmp_path, "def test_ok(): pass\n", "-q")
    assert set(out) == {"summary"} and out["summary"].startswith("1 passed")


def test_collection_errors_are_shown(tmp_path):
    out = run_pytest(tmp_path, "import missing_module_xyz\n", "-q")
    assert "missing_module_xyz" in out["failures"]


def test_many_failures_are_counted_and_bounded(tmp_path):
    source = "import pytest\n@pytest.mark.parametrize('n', range(80))\ndef test_bad(n): assert n < 0\n"
    out = run_pytest(tmp_path, source, "-q")
    assert "80 failed" in out["summary"] and "70 more failures" in out["failures"]
    assert len(out["failures"]) <= MAX_CHARS + 10


def test_other_runners_lose_only_their_passing_lines():
    vitest = ("\x1b[32m ✓\x1b[39m src/a.test.ts (4 tests) 3ms\n ❯ src/b.test.ts (2 tests | 1 failed) 5ms\n"
              " FAIL  src/b.test.ts > adds\nAssertionError: expected 3 to be 4\n"
              " Test Files  1 failed | 1 passed (2)\n      Tests  1 failed | 5 passed (6)\n   Duration  1s\n")
    out = summarize(vitest, succeeded=False)
    assert out["summary"] == "Tests  1 failed | 5 passed (6)"
    assert "expected 3 to be 4" in out["failures"] and "a.test.ts" not in out["failures"]
    cargo = "test a::ok ... ok\ntest a::bad ... FAILED\npanicked at src/a.rs:4\ntest result: FAILED. 1 passed; 1 failed\n"
    out = summarize(cargo, succeeded=False)
    assert out["summary"].startswith("test result: FAILED")
    assert "a::bad" in out["failures"] and "a::ok" not in out["failures"]


def test_failures_without_any_output_are_still_explained():
    out = summarize("", succeeded=False, error="program not found")
    assert out == {"summary": "failed before reporting any counts", "failures": "program not found"}
    assert without_passing("a\n\nb PASSED\nc") == "a\nc"

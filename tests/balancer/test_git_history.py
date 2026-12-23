import subprocess
from datetime import datetime

from balancer.git_history import git_history


def git(path, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test User", "-c", "user.email=test@example.com",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=path, text=True, encoding="utf-8",
    ).strip()


def test_not_a_repository_and_unborn_head(tmp_path):
    empty = {"commits": [], "head": "", "branches": {}}
    assert git_history(str(tmp_path / "nonexistent")) == empty
    assert git_history(str(tmp_path)) == empty
    git(tmp_path, "init", "-b", "main")
    assert git_history(str(tmp_path)) == empty


def test_graph_and_remote_reachability(tmp_path):
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "example.txt").write_bytes(b"one\ntwo\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Root")
    root = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-b", "feat/one")
    filename = "two spaces  ź.txt"
    (tmp_path / filename).write_bytes(b"hello\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Feature", "-m", "First line\n\nLast line")
    feature = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "update-ref", "refs/remotes/origin/feat/one", feature)
    git(tmp_path, "checkout", "main")
    git(tmp_path, "commit", "--allow-empty", "-m", "Empty")
    git(tmp_path, "merge", "--no-ff", "feat/one", "-m", "Merge feature")
    head = git(tmp_path, "rev-parse", "HEAD")
    result = git_history(str(tmp_path))
    assert result["branches"] == {"main": head, "feat/one": feature}
    assert result["head"] == head
    merge, *_, first = result["commits"]
    commits = {c["title"]: c for c in result["commits"]}
    assert first["sha"] == root and first["pushed"]
    assert first["files"] == [{"path": "example.txt", "added": 2, "deleted": 0}]
    assert merge["sha"] == head and not merge["pushed"]
    assert merge["parents"] == [commits["Empty"]["sha"], feature]
    assert merge["files"] == [{"path": filename, "added": 1, "deleted": 0}]
    assert not commits["Empty"]["files"]
    item = commits["Feature"]
    assert item["body"] == "First line\n\nLast line"
    assert item["author"] == "Test User"
    assert item["pushed"] and "origin/feat/one" in item["refs"]
    assert datetime.fromisoformat(item["date"]).tzinfo


def test_detached_head_and_remote_only_tip(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "commit", "--allow-empty", "-m", "Root")
    git(tmp_path, "checkout", "--detach")
    git(tmp_path, "commit", "--allow-empty", "-m", "Remote only")
    git(tmp_path, "update-ref", "refs/remotes/origin/side", "HEAD")
    git(tmp_path, "checkout", "--detach", "main")
    git(tmp_path, "commit", "--allow-empty", "-m", "Detached")
    data = git_history(str(tmp_path))
    assert data["head"] == git(tmp_path, "rev-parse", "HEAD")
    assert {c["title"]: c["pushed"] for c in data["commits"]} == {
        "Root": True, "Detached": False, "Remote only": True,
    }


def test_binary_changes_and_untrusted_paths(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "asset.bin").write_bytes(b"\0\1\2\3")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Binary asset")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "invalid"))
    data = git_history(str(tmp_path))
    assert data["commits"][0]["files"] == [
        {"path": "asset.bin", "added": 0, "deleted": 0}
    ]
    monkeypatch.chdir(tmp_path)
    for path in (".", "", str(tmp_path / ".." / tmp_path.name), r"\\server\share"):
        assert not git_history(path)["commits"]


def test_branch_tips_name_the_default_and_current_branch(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "commit", "--allow-empty", "-m", "Root")
    root = git(tmp_path, "rev-parse", "HEAD")
    assert git_history(str(tmp_path))["default"] == "main"
    git(tmp_path, "update-ref", "refs/remotes/origin/main", root)
    git(tmp_path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(tmp_path, "checkout", "-b", "work")
    data = git_history(str(tmp_path))
    assert (data["default"], data["current"]) == ("origin/main", "work")
    tips = {t["name"]: t for t in data["tips"]}
    assert set(tips) == {"main", "work", "origin/main"}
    assert tips["origin/main"]["remote"] and not tips["work"]["remote"]
    assert tips["work"]["sha"] == root and datetime.fromisoformat(tips["work"]["date"]).tzinfo
    git(tmp_path, "checkout", "--detach")
    assert git_history(str(tmp_path))["current"] == ""

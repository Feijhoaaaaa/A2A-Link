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


def commit(path, title):
    git(path, "commit", "--allow-empty", "-m", title)
    return git(path, "rev-parse", "HEAD")


def tip(data, name):
    return next(t for t in data["tips"] if t["name"] == name)


def test_local_branches_compared_with_github(tmp_path):
    git(tmp_path, "init", "-b", "develop")
    root = commit(tmp_path, "Root")
    shared = commit(tmp_path, "Shared")
    git(tmp_path, "update-ref", "refs/remotes/origin/develop", shared)
    git(tmp_path, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    git(tmp_path, "branch", "behind", root)
    git(tmp_path, "update-ref", "refs/remotes/origin/behind", shared)
    git(tmp_path, "checkout", "-b", "local-only", root)
    commit(tmp_path, "Mine")
    git(tmp_path, "checkout", "-b", "diverged")
    commit(tmp_path, "Mine too")
    git(tmp_path, "update-ref", "refs/remotes/origin/diverged", shared)
    data = git_history(str(tmp_path))
    assert data["default"] == "origin/develop"
    assert {t["name"]: t["compare"] for t in data["tips"] if not t["remote"]} == {
        "develop": {"base": "origin/develop", "ahead": 0, "behind": 0},
        "behind": {"base": "origin/behind", "ahead": 0, "behind": 1},
        "local-only": {"base": "origin/develop", "ahead": 1, "behind": 1},
        "diverged": {"base": "origin/diverged", "ahead": 2, "behind": 1},
    }


def test_repository_without_github_has_no_comparison(tmp_path):
    git(tmp_path, "init", "-b", "trunk")
    commit(tmp_path, "Root")
    data = git_history(str(tmp_path))
    assert tip(data, "trunk")["compare"] is None
    assert data["fetched"] is None


def test_uncommitted_files_and_linked_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("a")
    (repo / "b.txt").write_text("b")
    git(repo, "add", ".")
    commit(repo, "Root")
    assert git_history(str(repo))["dirty"] == 0
    git(repo, "worktree", "add", "-b", "side", str(tmp_path / "side copy"))
    git(repo, "mv", "a.txt", "renamed.txt")
    (repo / "b.txt").write_text("changed")
    (repo / "new ź.txt").write_text("new")
    (repo / "folder").mkdir()
    (repo / "folder" / "one.txt").write_text("1")
    (repo / "folder" / "two.txt").write_text("2")
    data = git_history(str(repo))
    assert data["dirty"] == 6  # every file in a new folder counts
    assert {c["path"]: c["status"] for c in data["changes"]} == {
        "a.txt": "deleted", "renamed.txt": "new", "b.txt": "modified", "new ź.txt": "new",
        "folder/one.txt": "new", "folder/two.txt": "new"}
    assert tip(data, "side")["worktree"] == "side copy"
    assert tip(data, "main")["worktree"] is None
    other = git_history(str(tmp_path / "side copy"))
    assert other["dirty"] == 0 and tip(other, "main")["worktree"] == "repo"


def test_foreign_owner_is_explained(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "main")
    commit(tmp_path, "Root")
    from balancer import git_history as module
    monkeypatch.setattr(module, "_git", lambda *a: (_ for _ in ()).throw(ValueError()))
    monkeypatch.setattr(module, "_foreign_owner", lambda path: True)
    data = git_history(str(tmp_path))
    assert data["commits"] == [] and "safe.directory" in data["error"]


def test_uncommitted_list_is_limited_and_survives_a_slow_scan(tmp_path, monkeypatch):
    from balancer import git_history as module
    git(tmp_path, "init", "-b", "main")
    commit(tmp_path, "Root")
    (tmp_path / "folder").mkdir()
    for i in range(3):
        (tmp_path / "folder" / f"{i}.txt").write_text("x")
    monkeypatch.setattr(module, "CHANGES_SHOWN", 2)
    data = git_history(str(tmp_path))
    assert data["dirty"] == 3 and len(data["changes"]) == 2
    real = module._git

    def slow(path, *args):
        if "--untracked-files=all" in args:
            raise ValueError
        return real(path, *args)
    monkeypatch.setattr(module, "_git", slow)
    data = git_history(str(tmp_path))
    assert data["dirty"] == 1 and data["changes"] == [{"path": "folder/", "status": "new"}]

import json

import pytest
from fastapi.testclient import TestClient

from balancer import git_refresh
from balancer.app import create_app
from balancer.git_history import git_history
from tests.balancer.test_git_history import commit, git


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """A clone whose origin is a local folder standing in for GitHub."""
    monkeypatch.setattr(git_refresh, "_PROTOCOLS", "file")
    monkeypatch.setattr(git_refresh, "_check_origin", lambda path: None)
    hub, local = tmp_path / "hub", tmp_path / "local"
    hub.mkdir()
    git(hub, "init", "-b", "main")
    (hub / "file.txt").write_text("one")
    git(hub, "add", ".")
    commit(hub, "Root")
    git(hub, "branch", "gone")
    git(tmp_path, "clone", str(hub), "local")
    return hub, local


def test_refresh_updates_only_github_branches(repos):
    hub, local = repos
    head = git(local, "rev-parse", "HEAD")
    (local / "file.txt").write_text("unsaved")
    # A mirror refspec would otherwise rewrite local branches.
    git(local, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
    newest = commit(hub, "Newer")
    git(hub, "branch", "-D", "gone")
    git(hub, "branch", "added")
    git(hub, "tag", "v1")
    git_refresh.refresh(str(local))
    data = git_history(str(local))
    names = {t["name"]: t["sha"] for t in data["tips"]}
    assert names == {"main": head, "origin/main": newest, "origin/added": newest}
    assert (local / "file.txt").read_text() == "unsaved" and data["dirty"] == 1
    assert git(local, "tag") == ""
    assert data["fetched"]


def test_failed_refresh_keeps_tree_and_time(repos):
    hub, local = repos
    git_refresh.refresh(str(local))
    before = git_history(str(local))
    hub.rename(hub.with_name("offline"))
    with pytest.raises(ValueError, match="could not be reached"):
        git_refresh.refresh(str(local))
    assert git_history(str(local)) == before


@pytest.mark.parametrize("origin", ["https://example.com/a/b", "https://u:secret@github.com/a/b", None])
def test_only_github_origins(tmp_path, origin):
    git(tmp_path, "init", "-b", "main")
    if origin:
        git(tmp_path, "remote", "add", "origin", origin)
    with pytest.raises(ValueError) as err:
        git_refresh.refresh(str(tmp_path))
    assert "GitHub" in str(err.value) and "secret" not in str(err.value)


def test_refresh_route(repos, tmp_path, monkeypatch):
    hub, local = repos
    monkeypatch.setenv("A2A_LINK_PROJECTS", json.dumps({"Demo": str(local)}))
    newest = commit(hub, "Newer")
    with TestClient(create_app(str(tmp_path / "a.db"))) as client:
        assert client.post("/projects/Unknown/git/refresh").status_code == 404
        data = client.post("/projects/Demo/git/refresh").json()
        assert newest in {t["sha"] for t in data["tips"]}
        hub.rename(hub.with_name("offline"))
        assert client.post("/projects/Demo/git/refresh").status_code == 503

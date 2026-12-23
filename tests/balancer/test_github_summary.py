from unittest.mock import patch

import pytest

from balancer.github_summary import github_summary


@pytest.mark.parametrize("origin", [
    "https://github.com/acme/demo.git", "git@github.com:acme/demo.git",
    "ssh://git@github.com/acme/demo",
])
def test_summary_from_origin(tmp_path, origin):
    def fake(*args):
        if args[0] == "api":
            assert "--hostname" in args and "GET" in args
            assert "repos/acme/demo/commits?per_page=20" in args
            return [{"sha": "abc", "title": "Title", "url": "https://github.com/acme/demo/commit/abc"}]
        assert args[1] == "list"
        assert "github.com/acme/demo" in args
        return []
    with patch("balancer.github_summary._git", return_value=origin), \
         patch("balancer.github_summary._gh", side_effect=fake):
        result = github_summary(str(tmp_path))
    assert result["repo"] == "acme/demo"
    assert result["commits"][0]["title"] == "Title"
    assert result["issues"] == result["prs"] == result["runs"] == []


@pytest.mark.parametrize("origin", [
    "https://github.com.evil.example/a/b", "https://username:secret@github.com/a/b",
    "https://github.com/a/b?secret", "git@github.com:../repo", "https://github.com/a/..",
    "file:///local", "https://github.com/a/b/c", "https://github.com/a/.git", "",
])
def test_rejects_invalid_origins_before_network(tmp_path, origin):
    with patch("balancer.github_summary._git", return_value=origin), \
         patch("balancer.github_summary._gh") as gh, pytest.raises(ValueError) as err:
        github_summary(str(tmp_path))
    gh.assert_not_called()
    assert "secret" not in str(err.value)


def test_errors_are_sanitized(tmp_path):
    with patch("balancer.github_summary._git", return_value="git@github.com:a/b"), \
         patch("balancer.github_summary._gh", side_effect=OSError("secret")), \
         pytest.raises(ValueError) as err:
        github_summary(str(tmp_path))
    assert "secret" not in str(err.value)


def test_local_mapping_without_origin(tmp_path, monkeypatch):
    import json
    monkeypatch.setenv("A2A_LINK_HOME", str(tmp_path))
    (tmp_path / "github-projects.json").write_text(json.dumps({tmp_path.resolve().as_posix(): "acme/demo"}))
    with patch("balancer.github_summary._git") as git, patch("balancer.github_summary._gh", return_value=[]):
        assert github_summary(str(tmp_path))["repo"] == "acme/demo"
    git.assert_not_called()

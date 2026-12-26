import pathlib

import pytest

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote as _git_remote
from agent_toolkit._testing import git_repository


@pytest.mark.parametrize(
    ("remote_url", "expected"),
    [
        ("https://github.com/ak110/dotfiles.git", "github.com/ak110/dotfiles"),
        ("https://github.com/owner/repo", "github.com/owner/repo"),
        ("https://GitHub.com/AK110/Dotfiles", "github.com/ak110/dotfiles"),
        ("git@github.com:ak110/dotfiles.git\n", "github.com/ak110/dotfiles"),
        ("ssh://git@github.com/ak110/dotfiles.git", "github.com/ak110/dotfiles"),
        ("ssh://git@github.com:22/ak110/dotfiles.git", "github.com/ak110/dotfiles"),
        ("ssh://git@gitlab.example.com:2222/group/sub/repo.git", "gitlab.example.com/group/sub/repo"),
        ("https://github.com:443/ak110/dotfiles.git", "github.com/ak110/dotfiles"),
        ("github.com/ak110/dotfiles", "github.com/ak110/dotfiles"),
        ("gitlab.example.com/group/sub/repo", "gitlab.example.com/group/sub/repo"),
    ],
)
def test_normalize_remote_url(remote_url: str, expected: str) -> None:
    assert _git_remote.normalize_remote_url(remote_url) == expected


@pytest.mark.parametrize("remote_url", ["", "not-a-url", "/home/user/dotfiles", "https://github.com/ak110"])
def test_normalize_remote_url_rejects_invalid_value(remote_url: str) -> None:
    with pytest.raises(ActionableError, match="リモートURLとして解析できません") as error_info:
        _git_remote.normalize_remote_url(remote_url)

    assert "git remote get-url origin" in error_info.value.next_action


def test_resolve_repo_identifier_reads_legacy_local_path(tmp_path: pathlib.Path) -> None:
    git_repository.init_repository(tmp_path, origin="git@github.com:Example/Repo.git")

    assert _git_remote.resolve_repo_identifier(str(tmp_path)) == "github.com/example/repo"


@pytest.mark.parametrize("kind", ["missing", "no-remote"])
def test_resolve_repo_identifier_returns_none_for_unresolvable_path(tmp_path: pathlib.Path, kind: str) -> None:
    target = tmp_path / kind
    if kind == "no-remote":
        git_repository.init_repository(target)

    assert _git_remote.resolve_repo_identifier(str(target)) is None


@pytest.mark.parametrize(
    ("value", "hostname", "project_path", "port", "protocol"),
    [
        ("https://github.com/ak110/dotfiles.git", "github.com", "ak110/dotfiles", None, "https"),
        ("git@gitlab.example.com:group/sub/repo.git", "gitlab.example.com", "group/sub/repo", None, None),
        ("ssh://git@github.com:22/ak110/dotfiles.git", "github.com", "ak110/dotfiles", 22, "ssh"),
        ("gitlab.example.com/group/repo", "gitlab.example.com", "group/repo", None, None),
        ("ak110/dotfiles", None, "ak110/dotfiles", None, None),
        ("http://10.230.22.47:40108/AIWG/aitools", "10.230.22.47", "AIWG/aitools", 40108, "http"),
        ("gitlab.example.com:8443/group/sub/repo.git", "gitlab.example.com", "group/sub/repo", 8443, None),
    ],
)
def test_parse_remote_location(
    value: str, hostname: str | None, project_path: str, port: int | None, protocol: str | None
) -> None:
    assert _git_remote.parse_remote_location(value) == _git_remote.RemoteLocation(hostname, project_path, port, protocol)


@pytest.mark.parametrize("value", ["", "dotfiles", "https://github.com/ak110"])
def test_parse_remote_location_rejects_value_without_project_path(value: str) -> None:
    with pytest.raises(ValueError, match="リモートのプロジェクトのパスを取り出せない"):
        _git_remote.parse_remote_location(value)


def test_origin_url_and_remote_urls_read_configured_remotes(tmp_path: pathlib.Path) -> None:
    repository = git_repository.init_repository(tmp_path / "repository", origin="https://github.com/ak110/dotfiles.git")
    git_repository.run_git(repository, "remote", "add", "fork", "git@github.com:other/dotfiles.git")
    outside = tmp_path / "outside"
    outside.mkdir()

    assert _git_remote.origin_url(repository) == "https://github.com/ak110/dotfiles.git"
    assert sorted(_git_remote.remote_urls(repository, timeout=30)) == [
        "git@github.com:other/dotfiles.git",
        "https://github.com/ak110/dotfiles.git",
    ]
    assert _git_remote.origin_url(outside) is None
    assert _git_remote.remote_urls(outside, timeout=30) == []


def test_empty_identifier_is_not_the_repository_of_the_current_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_repository.init_repository(tmp_path, origin="git@github.com:Example/Repo.git")
    monkeypatch.chdir(tmp_path)

    assert _git_remote.resolve_repo_identifier("") is None


def test_resolve_repo_identifier_returns_none_for_unknown_user_home() -> None:
    assert _git_remote.resolve_repo_identifier("~no-such-user-for-test/repo") is None

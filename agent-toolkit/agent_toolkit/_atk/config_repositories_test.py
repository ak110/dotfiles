import json
import pathlib

import pytest

from agent_toolkit._atk import config, config_repositories, config_repositories_cli, config_screen, config_settings
from agent_toolkit._common import usage_settings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main, _saved, _write_config

__all__ = ["_isolate_platformdirs"]


def test_repositories_terminal_summary_preserves_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_repositories_cli, "is_human_terminal", lambda _stream: True)
    repo = "example.org/team/repo"
    assert _main(tmp_path, "config", "repos", "add", repo, "--edit", "awi", "--platforms", "linux") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "repos", "list") == 0
    shown = capsys.readouterr().out
    assert repo in shown and "編集: AWIのみ" in shown and "検証OS: linux" in shown
    assert _main(tmp_path, "config", "repos", "list", "--json") == 0
    assert json.loads(capsys.readouterr().out)[repo] == {"edit": "awi", "process_loop": False, "platforms": ["linux"]}


def test_unknown_user_home_is_refused_with_a_reason(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    unknown = "~no-such-user-for-test/repo"
    stored = json.dumps({unknown: {"edit": "awi"}})
    for arguments in (["repos", "add", unknown, "--edit", "awi"], ["set", "repositories", stored]):
        assert _main(tmp_path, "config", *arguments) == 2
        assert f"ユーザーがこのホストにいない: {unknown}" in capsys.readouterr().err


def test_adding_a_missing_local_path_is_refused_without_registering(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    missing = str(tmp_path / "missing")
    for value in (missing, "./missing", "~/missing-repository-for-test"):
        assert _main(tmp_path, "config", "repos", "add", value, "--edit", "awi") == 2
        assert "repoに指定したパスが存在しない" in capsys.readouterr().err
        with pytest.raises(ValueError, match="パスが存在しない"):
            config_screen.update_settings({"action": "repo", "operation": "add", "repo": value, "edit": "awi"})
    assert config_settings.repository_settings(check_paths=False) == {}


def test_adding_a_repository_without_origin_checks_the_given_path(tmp_path: pathlib.Path) -> None:
    repository = git.init_repository(tmp_path / "repo", commit_message="初期履歴")
    other = git.init_repository(tmp_path / "other", commit_message="初期履歴")
    linked = tmp_path / "linked"
    git.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
    base = ("config", "repos", "add", str(repository), "--edit", "awi", "--path")
    for path in (tmp_path / "missing", other):
        assert _main(tmp_path, *base, str(path)) == 2
    assert config_settings.repository_settings(check_paths=False) == {}
    assert _main(tmp_path, *base, str(linked)) == 0
    assert config_settings.repository_settings()[str(repository)]["path"] == str(linked)


def test_registration_whose_path_disappeared_can_be_changed_and_removed(tmp_path: pathlib.Path) -> None:
    repository = git.init_repository(tmp_path / "repo", commit_message="初期履歴")
    assert _main(tmp_path, "config", "repos", "add", str(repository), "--edit", "awi") == 0
    repository.rename(tmp_path / "moved")
    assert _main(tmp_path, "config", "repos", "set", str(repository), "--edit", "deny") == 0
    assert config_settings.repository_settings(check_paths=False)[str(repository)]["edit"] == "deny"
    assert _main(tmp_path, "config", "repos", "remove", str(repository)) == 0
    assert config_settings.repository_settings(check_paths=False) == {}


def test_repository_cli_round_trip(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo_id = "example.test/team/repo"
    assert _main(tmp_path, "config", "repos", "add", "git@example.test:team/repo.git", "--edit", "awi") == 0
    assert _main(tmp_path, "config", "repos", "add", repo_id, "--edit", "allow") == 2
    assert _main(tmp_path, "config", "repos", "set", repo_id, "--platforms", "windows", "--no-process-loop") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "repos", "list") == 0
    stored = json.loads(capsys.readouterr().out)
    assert stored[repo_id] == {"edit": "awi", "process_loop": False, "platforms": ["windows"]}
    before = config_settings.config_file_path().read_bytes()
    assert _main(tmp_path, "config", "set", "repositories", json.dumps({repo_id: {"edit": "bad"}})) == 2
    assert config_settings.config_file_path().read_bytes() == before
    assert _main(tmp_path, "config", "repos", "remove", repo_id) == 0
    assert json.loads(_saved(tmp_path)["repositories"]) == {}
    assert _main(tmp_path, "config", "repos", "remove", repo_id) == 2


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"platforms": "mac"}, "platformsに使える値はlinux、windows"),
        ({"branches": "main"}, "default_branchが必要"),
        ({"repo": "github.com/example/registered"}, "一覧にあるこのリポジトリの登録で属性を変更する"),
        ({"action": "temporary-value", "key": "claude_payg_weekly_budget_usd", "value": "zz"}, "0以上の数値（USD）"),
        (
            {"action": "temporary", "key": "claude_code_mode", "value": "true", "until": "2020-01-01T00:00:00Z"},
            "一時指定の期限が過ぎている。今より後の日時を指定する",
        ),
        ({"action": "temporary", "key": "claude_code_mode", "value": "true", "until": "x"}, "時差付きの日時で指定する"),
    ],
    ids=["choice", "missing_branch", "registered", "temporary_value", "past", "deadline_format"],
)
def test_a_refusal_on_the_settings_screen_points_to_its_fields_and_not_to_the_cli(
    payload: dict[str, str], expected: str, tmp_path: pathlib.Path
) -> None:
    assert _main(tmp_path, "config", "repos", "add", "github.com/example/registered", "--edit", "awi") == 0
    form = {"action": "repo", "operation": "add", "repo": "github.com/example/new", "edit": "awi"}
    with pytest.raises(ValueError, match=expected) as caught:
        config_screen.update_settings(form | payload)
    assert type(caught.value) is ValueError
    assert not any(word in str(caught.value) for word in ("--", "atk config", "pydantic"))


@pytest.mark.parametrize("content", [b"{broken", b"\xff", b"[]"])
def test_a_broken_temporary_settings_file_is_named_with_the_way_to_fix_it(content: bytes, tmp_path: pathlib.Path) -> None:
    path = usage_settings.settings_path()
    assert path.is_relative_to(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with pytest.raises(ActionableError) as caught:
        config_screen.update_settings({"action": "temporary-clear"})
    assert f"`{path}`をUTF-8のJSON" in caught.value.next_action


def test_repository_short_name_cli_and_settings_share_the_same_value(tmp_path: pathlib.Path) -> None:
    repo = "github.com/example/long-repo"
    assert _main(tmp_path, "config", "repos", "add", repo, "--edit", "awi", "--short-name", "  作業  ") == 0
    assert config_settings.repository_settings()[repo]["short_name"] == "作業"
    config_screen.update_settings({"action": "repo", "operation": "set", "repo": repo, "short_name": "運用"})
    assert config_settings.repository_settings()[repo]["short_name"] == "運用"
    assert _main(tmp_path, "config", "repos", "set", repo, "--short-name", "") == 0
    assert config_settings.repository_settings()[repo] == {
        "edit": "awi",
        "process_loop": False,
        "platforms": ["linux", "windows"],
    }


def test_repository_short_name_is_shared_only_for_remote_identity() -> None:
    repo = "github.com/example/long-repo"
    item: config_repositories.RepositoryEntry = {"edit": "awi", "short_name": "共有", "path": "/clone", "process_loop": True}
    shared = config_repositories.shared_attributes(item)
    assert shared == {"edit": "awi"}
    assert "short_name" not in config_repositories.host_attributes(item)
    parsed = config_repositories.parse_shared(json.dumps({repo: shared}))
    assert config_repositories.merge(parsed, {}, {repo: "共有"})[repo]["short_name"] == "共有"
    assert config_repositories.merge({}, {}, {repo: "共有"}) == {}


def test_local_and_worktree_identity(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = git.init_repository(tmp_path / "repo", commit_message="初期履歴")
    linked = tmp_path / "linked"
    git.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
    monkeypatch.chdir(tmp_path)
    assert _main(tmp_path, "config", "repos", "add", "./linked", "--edit", "allow", "--process-loop") == 0
    current = config.resolve_configured_repositories()
    assert [(item.repo_id, item.worktree) for item in current] == [(str(repository), linked)]
    assert config_repositories.identifier(str(repository))[0] == config_repositories.identifier(str(linked))[0]
    git.run_git(repository, "remote", "add", "origin", "git@example.test:team/repo.git")
    assert config_repositories.identifier(str(linked))[0] == "example.test/team/repo"


def test_supplied_repository_settings_resolve_targets_and_branches_without_saving(tmp_path: pathlib.Path) -> None:
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git")
    repo_id = "example.test/team/repo"
    _write_config(
        tmp_path,
        {
            "repositories": json.dumps(
                {
                    repo_id: {
                        "edit": "allow",
                        "path": str(repository),
                        "process_loop": True,
                        "branches": ["release", "main"],
                        "default_branch": "main",
                    }
                }
            ),
        },
    )
    path = config_settings.config_file_path()
    before = path.read_bytes()
    settings = config_settings.repository_settings()
    resolved = config.resolve_configured_repositories(settings=settings)
    branches = config.repository_branch_settings(settings=settings)
    assert {(item.key, item.worktree) for item in resolved} == {
        (f"{repo_id}@release", repository),
        (f"{repo_id}@main", repository),
    }
    assert branches[repo_id].branches == ("release", "main")
    assert branches[repo_id].default_branch == "main"
    assert path.read_bytes() == before
    assert config.resolve_configured_repositories() == resolved
    assert config.repository_branch_settings() == branches


def test_repair_missing_process_loop_path(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git")
    _write_config(
        tmp_path,
        {
            "repositories": json.dumps(
                {
                    "example.test/team/repo": {
                        "edit": "allow",
                        "process_loop": True,
                        "path": str(tmp_path / "missing"),
                    }
                }
            )
        },
    )
    assert _main(tmp_path, "config", "repos", "list") == 0
    assert "missing" in capsys.readouterr().out
    assert _main(tmp_path, "config", "repos", "set", "example.test/team/repo", "--path", str(repository)) == 0
    assert config.resolve_configured_repositories()[0].worktree == repository
    assert _main(tmp_path, "config", "repos", "set", "example.test/team/repo", "--no-process-loop", "--path", "") == 0
    assert "path" not in json.loads(_saved(tmp_path)["repositories"])["example.test/team/repo"]


@pytest.mark.parametrize(
    "item",
    [
        {"edit": "allow", "process_loop": 1},
        {"edit": "allow", "platforms": []},
        {"edit": "allow", "platforms": ["macos"]},
        {"edit": "allow", "platforms": ["linux", "linux"]},
        {"edit": "allow", "path": 1},
        {"edit": "allow", "short_name": 1},
        {"edit": "allow", "extra": True},
    ],
)
def test_reject_invalid_attributes(item: dict, tmp_path: pathlib.Path) -> None:
    assert _main(tmp_path, "config", "set", "repositories", json.dumps({"example.test/team/repo": item})) == 2
    assert not config_settings.config_file_path().exists()


def test_array_update_and_list_matches_show(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    key = "remote_hosts"
    assert _main(tmp_path, "config", "add", key, "host") == 0
    before = config_settings.config_file_path().read_bytes()
    assert _main(tmp_path, "config", "add", key, "host") == 0
    assert config_settings.config_file_path().read_bytes() == before
    assert _main(tmp_path, "config", "remove", key, "missing") == 2
    assert "host" in capsys.readouterr().err
    assert _main(tmp_path, "config", "remove", key, "host") == 0
    assert _main(tmp_path, "config", "add", "repositories", "host") == 2
    capsys.readouterr()
    assert _main(tmp_path, "config", "list") == 0
    listed = capsys.readouterr().out
    assert _main(tmp_path, "config", "show") == 0
    assert capsys.readouterr().out == listed


@pytest.mark.cpu_limit(
    1.5, reason="ベアoriginへ2ブランチをプッシュし、登録時のorigin照会を実Gitで確かめる（Linux CPU合計約0.6秒）。"
)
def test_branch_registration_round_trip(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    origin = git.init_bare_repository(tmp_path / "origin.git")
    repository = git.init_repository(tmp_path / "repo", initial_branch="main", origin=str(origin), commit_message="base")
    git.run_git(repository, "push", "--quiet", "origin", "main", "main:release")
    original = remote.normalize_remote_url
    monkeypatch.setattr(
        remote, "normalize_remote_url", lambda value: "example.test/team/repo" if value == str(origin) else original(value)
    )
    repo_id = "example.test/team/repo"
    base = ("config", "repos", "add", str(repository), "--edit", "allow", "--process-loop")
    assert _main(tmp_path, *base, "--branches", "release,main", "--merge-from", "main=release") == 2
    assert "default_branch" in capsys.readouterr().err
    assert _main(tmp_path, *base, "--branches", "release,missing", "--default-branch", "release") == 2
    assert "originに無いブランチ" in capsys.readouterr().err
    assert _main(tmp_path, *base, "--branches", "release,main", "--default-branch", "other") == 2
    assert "登録したブランチ: release, main" in capsys.readouterr().err
    assert not config_settings.config_file_path().exists() or repo_id not in _saved(tmp_path).get("repositories", "{}")
    assert _main(tmp_path, *base, "--branches", "release,main", "--default-branch", "main", "--merge-from", "main=release") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "repos", "list") == 0
    stored = json.loads(capsys.readouterr().out)[repo_id]
    assert stored["branches"] == ["release", "main"]
    assert (stored["default_branch"], stored["merge_from"]) == ("main", {"main": "release"})
    assert [(item.key, item.branch) for item in config.resolve_configured_repositories()] == [
        (f"{repo_id}@release", "release"),
        (f"{repo_id}@main", "main"),
    ]
    assert _main(tmp_path, "config", "repos", "set", repo_id, "--branches", "") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "repos", "list") == 0
    assert set(json.loads(capsys.readouterr().out)[repo_id]) == {"edit", "path", "process_loop", "platforms"}
    assert [(item.key, item.branch) for item in config.resolve_configured_repositories()] == [(repo_id, None)]


def test_github_submission_settings(tmp_path: pathlib.Path) -> None:
    repo = "github.com/owner/repo"
    assert (
        _main(
            tmp_path,
            "config",
            "repos",
            "add",
            repo,
            "--edit",
            "awi",
            "--github-issues",
            "--github-issue-trusted-authors",
            "Owner,External",
        )
        == 0
    )
    assert config_settings.repository_settings()[repo]["github_issues"] is True
    assert config_settings.repository_settings()[repo]["github_issue_trusted_authors"] == ["owner", "external"]
    assert _main(tmp_path, "config", "repos", "set", repo, "--github-issue-trusted-authors", "") == 0
    assert config_settings.repository_settings()[repo]["github_issue_trusted_authors"] == []
    assert (
        _main(tmp_path, "config", "repos", "set", repo, "--no-github-issues", "--github-issue-trusted-authors", "@default") == 0
    )
    assert config_settings.repository_settings()[repo].get("github_issues", False) is False
    assert config_settings.repository_settings()[repo].get("github_issue_trusted_authors") is None


def test_registration_can_be_changed_after_its_clone_is_gone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_id, clone, moved = "example.test/team/repo", tmp_path / "clone", tmp_path / "moved"
    git.init_repository(clone)
    git.run_git(clone, "remote", "add", "origin", f"https://{repo_id}")
    assert _main(tmp_path, "config", "repos", "add", repo_id, "--edit", "allow", "--path", str(clone), "--process-loop") == 0
    clone.rename(moved)
    capsys.readouterr()
    assert _main(tmp_path, "config", "repos", "set", repo_id, "--process-loop") == 2
    assert "クローンではない" in capsys.readouterr().err
    assert _main(tmp_path, "config", "repos", "set", repo_id, "--edit", "awi", "--no-process-loop") == 0
    entry = config_settings.repository_settings()[repo_id]
    assert (entry["edit"], entry["process_loop"]) == ("awi", False)

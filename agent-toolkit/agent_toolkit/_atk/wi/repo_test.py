import json
import pathlib
import shlex

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import repo as repo_module
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_entry_files import entry_path
from agent_toolkit.atk_test import _setup_notes


def _failure_and_next_action(stderr: str, check: Check | None = None) -> tuple[str, str]:
    lines = stderr.splitlines()
    assert [line for line in lines if line.startswith("失敗: ")] == [lines[0]]
    if check is not None:
        assert lines.pop(1) == check
    assert lines[1].startswith("次の操作: ")
    return lines[0], lines[1]


def test_resolve_repo_id_or_raise_guides_target_repo_option() -> None:
    with pytest.raises(WebInputError, match="パスが存在せずリモートURLとしても解析できない") as error_info:
        repo_module.resolve_repo_id_or_raise("not-a-repository")

    assert "`--target-repo`へローカルworktreeのパス、リモートURL、登録済みの短縮名" in error_info.value.next_action


def test_resolve_repo_id_reports_one_failure_line(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        repo_module.resolve_repo_id("not-a-repository")

    assert exc_info.value.code == 2
    failure, next_action = _failure_and_next_action(capsys.readouterr().err, Check.MISTAKE)
    assert "not-a-repository" in failure
    assert "--target-repo" in next_action


@pytest.mark.parametrize("command", [["wi", "list", "--skip-pull"], ["wi", "list", "--skip-pull", "--target-branch=auto"]])
def test_unknown_user_home_reports_one_failure_line(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    _setup_notes(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        atk.main([*command, "--target-repo", "~no-such-user-for-test/repo"], home=tmp_path)

    assert exc_info.value.code == 2
    failure, next_action = _failure_and_next_action(capsys.readouterr().err, Check.MISTAKE)
    assert "~no-such-user-for-test/repo" in failure and "--target-repo" in next_action


def test_local_worktree_of_unknown_user_home_is_not_found(capsys: pytest.CaptureFixture[str]) -> None:
    unknown = "~no-such-user-for-test/repo"
    with pytest.raises(SystemExit):
        repo_module.resolve_local_worktree(unknown)
    assert "ローカルパスとして存在しない" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        repo_module.resolve_add_target(unknown)
    assert "パスが存在せずリモートURLとしても解析できない" in capsys.readouterr().err


def test_resolve_head_commit_without_commit_asks_to_check_history(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_repository.init_repository(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        repo_module.resolve_head_commit(tmp_path)

    assert exc_info.value.code == 2
    _failure, next_action = _failure_and_next_action(capsys.readouterr().err)
    assert f"作業ツリー（{tmp_path}）の中で`git log -1`" in next_action


@pytest.mark.parametrize(
    ("content", "exit_code"),
    [("---\ntype: awi\nstate: inbox\n---\n\n本文\n", 2), ("---\ntarget_repo: [\n---\n\n本文\n", 1)],
)
def test_edit_without_target_repo_guides_to_executable_show(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], content: str, exit_code: int
) -> None:
    notes = _setup_notes(tmp_path)
    git_repository.init_repository(notes, initial_branch="main")
    path = entry_path(notes, "20260101-000000-001.md")
    path.write_text(content, encoding="utf-8")
    before = git_repository.commit_all(notes, "初期状態")
    replacement = tmp_path / "replacement.md"
    replacement.write_text("# 新しい本文\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        atk.main(
            ["wi", "edit", path.name, "--target-repo=github.com/example/foo", "--body-file", str(replacement)],
            home=tmp_path,
            _output_capture_active=True,
        )

    assert exc_info.value.code == exit_code
    captured = capsys.readouterr()
    _failure, next_action = _failure_and_next_action(captured.err, Check.MISTAKE)
    if exit_code == 2:
        argv = shlex.split(next_action.split("`")[1])
        assert argv == ["atk", "wi", "show", path.name]
    else:
        assert str(path) in next_action and "state" in next_action
        argv = ["atk", "wi", "show", path.name]
    with pytest.raises(SystemExit) as shown:
        atk.main([*argv[1:], "--skip-pull"], home=tmp_path, _output_capture_active=True)
    assert shown.value.code == 0
    assert content in capsys.readouterr().out
    assert path.read_bytes() == content.encode("utf-8")
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == before


def test_verify_target_repo_content_mismatch_guides_actual_value(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "20260101-000000-001.md"

    with pytest.raises(SystemExit) as exc_info:
        repo_module.verify_target_repo_content(
            path, "---\ntarget_repo: github.com/example/other\ntype: awi\n---\n\n本文\n", "github.com/example/foo"
        )

    assert exc_info.value.code == 2
    _failure, next_action = _failure_and_next_action(capsys.readouterr().err, Check.MISTAKE)
    assert "`--target-repo=github.com/example/other`" in next_action


def _register(monkeypatch: pytest.MonkeyPatch, **short_names: str) -> None:
    repositories = {
        repo_id: {"edit": "allow", "short_name": short_names.get(repo_id.rpartition("/")[2], "")}
        for repo_id in ("github.com/me/dotfiles", "github.com/me/tasks", "github.com/you/tasks")
    }
    monkeypatch.setenv(config_settings.config_env_name("repositories"), json.dumps(repositories))


def test_registered_name_selects_its_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch, dotfiles="Dots")
    assert repo_module.resolve_repo_id_or_raise("dotfiles") == "github.com/me/dotfiles"
    assert repo_module.resolve_repo_id_or_raise("dots") == "github.com/me/dotfiles"
    for unknown in ("absent", "me/dotfiles"):
        with pytest.raises(WebInputError, match="パスが存在せずリモートURLとしても解析できない"):
            repo_module.resolve_repo_id_or_raise(unknown)


def test_registered_name_shared_by_repositories_is_refused_with_the_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch, dotfiles="docs")
    with pytest.raises(WebInputError, match=r"github\.com/me/tasks、github\.com/you/tasks"):
        repo_module.resolve_repo_id_or_raise("tasks")


def test_local_directory_is_preferred_to_a_registered_name(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _register(monkeypatch)
    git_repository.init_repository(tmp_path / "dotfiles")
    git_repository.run_git(tmp_path / "dotfiles", "remote", "add", "origin", "https://github.com/fork/dotfiles.git")
    monkeypatch.chdir(tmp_path)
    assert repo_module.resolve_repo_id_or_raise("dotfiles") == "github.com/fork/dotfiles"

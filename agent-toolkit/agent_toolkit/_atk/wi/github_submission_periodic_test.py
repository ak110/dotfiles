import datetime
import pathlib
import shlex
import subprocess
from collections.abc import Callable

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_settings
from agent_toolkit._atk.wi import alerts, entries, frontmatter, public_post_alerts
from agent_toolkit._atk.wi.alerts_test import _forge_responses, _prepare_alert_cli, _saved_awis_by_heading
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.wi_mutations_support import _init_notes_with_origin


def _invoke_alert_cli(repo: pathlib.Path, *extra: str) -> int:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "check-alerts", "--target-repo", str(repo), *extra], now=datetime.datetime(2026, 1, 1))
    assert isinstance(result.value.code, int)
    return result.value.code


def _github_response(repo_id: str, *, issues: object) -> Callable[[list[str]], object]:
    def response(command: list[str]) -> object:
        if command[:3] == ["gh", "run", "list"]:
            return []
        match command[6]:
            case "repos/owner/repo":
                return {
                    "visibility": "public",
                    "private": False,
                    "full_name": "owner/repo",
                    "owner": {"type": "User", "login": "owner"},
                }
            case "repos/owner/repo/issues?state=open&per_page=100":
                return issues
            case "repos/owner/repo/pulls?state=open&per_page=100":
                return [[]]
            case _:
                pytest.fail(f"想定外の照会: {command}")

    return response


@pytest.mark.usefixtures("leaf_git_commands")
def test_alert_cli_checks_ci_every_time_and_imports_only_enabled_github(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = _prepare_alert_cli(monkeypatch, tmp_path, mock_notes=False)
    remote = tmp_path / "notes.git"
    _init_notes_with_origin(notes, remote)
    repo_id = "github.com/owner/repo"
    settings: dict[str, dict] = {}
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: settings)
    issue = {"state": "open", "number": 7, "html_url": f"https://{repo_id}/issues/7", "user": {"login": "owner"}}
    calls: list[list[str]] = []
    _forge_responses(monkeypatch, _github_response(repo_id, issues=[[issue]]), calls)

    assert _invoke_alert_cli(repo) == 0
    assert [command[:3] for command in calls] == [["gh", "run", "list"]] * 2
    assert "CI失敗監視:" in capsys.readouterr().out
    calls.clear()

    settings[repo_id] = {"github_issues": True}
    for _ in range(2):
        assert _invoke_alert_cli(repo) == 0
        assert ["gh", "run", "list"] in [command[:3] for command in calls]
        assert any("issues?state=open" in " ".join(command) for command in calls)
        calls.clear()
    assert alerts.existing_github_sources(notes, repo_id, entry_type="awi") == {f"https://{repo_id}/issues/7"}
    assert len(_saved_awis_by_heading(notes)) == 1
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(remote, "rev-parse", "main")


@pytest.mark.usefixtures("leaf_git_commands")
def test_alert_cli_reports_import_failure_with_exit_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, notes = _prepare_alert_cli(monkeypatch, tmp_path, mock_notes=False)
    _init_notes_with_origin(notes, tmp_path / "notes.git")
    repo_id = "github.com/owner/repo"
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {repo_id: {"github_issues": True}})
    _forge_responses(monkeypatch, _github_response(repo_id, issues=[[{"number": 2}]]), [])

    assert _invoke_alert_cli(repo) == 1
    captured = capsys.readouterr()
    assert "GitHubのIssueとPRの取込" not in captured.out
    assert f"失敗: GitHubのIssueとPRを取り込めません（{repo_id}）" in captured.err


def test_alert_cli_rejects_removed_periodic_option(tmp_path: pathlib.Path) -> None:
    assert _invoke_alert_cli(tmp_path, "--periodic") == 2


def test_gitlab_schedule_failure_is_submitted_once(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    repo, notes = _prepare_alert_cli(monkeypatch, tmp_path, forge="gitlab")
    schedule_list = "projects/owner%2Frepo/pipeline_schedules?per_page=100"

    def response(command: list[str]) -> object:
        assert command[0] == "glab"
        if command[1:3] == ["ci", "list"] or "/protected_branches?" in command[2]:
            return []
        if command[2] == schedule_list:
            return [{"id": 1, "ref": "main", "active": True}]
        return {"last_pipeline": {"id": 23, "status": "failed", "ref": "main"}}

    calls: list[list[str]] = []
    _forge_responses(monkeypatch, response, calls)
    for expected_checks in (1, 2):
        assert _invoke_alert_cli(repo) == 0
        assert sum(schedule_list in command for command in calls) == expected_checks
    assert list(_saved_awis_by_heading(notes)) == ["# パイプライン23失敗"]


@pytest.mark.usefixtures("leaf_git_commands")
def test_import_refreshes_and_publishes_shared_queue(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    repo, notes = _prepare_alert_cli(monkeypatch, tmp_path, mock_notes=False)
    remote = tmp_path / "notes.git"
    _init_notes_with_origin(notes, remote)
    other = tmp_path / "other-notes"
    git_repository.run_git(tmp_path, "clone", "--branch", "main", str(remote), str(other))
    git_repository.run_git(other, "config", "user.name", "queue-test")
    git_repository.run_git(other, "config", "user.email", "queue-test@example.invalid")
    repo_id = "github.com/owner/repo"
    existing_url = f"https://{repo_id}/issues/7"
    proposal_url = f"https://{repo_id}/pull/8"
    path = entries.entry_path(other, "20251113-101112-001.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        frontmatter.serialize_frontmatter(
            {"state": "adopted", "type": "awi", "target_repo": repo_id, "github_source": existing_url},
            "\n# 共有済みの報告\n",
        ),
        encoding="utf-8",
    )
    git_repository.run_git(other, "add", "-A")
    git_repository.run_git(other, "commit", "-m", "save existing issue")
    git_repository.run_git(other, "push")
    assert alerts.existing_github_sources(notes, repo_id) == set()
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: {repo_id: {"github_issues": True}})

    def response(command: list[str]) -> object:
        if command[:3] == ["gh", "run", "list"]:
            return []
        assert command[:6] == ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        match command[6]:
            case "repos/owner/repo":
                return {
                    "visibility": "public",
                    "private": False,
                    "full_name": "owner/repo",
                    "owner": {"type": "User", "login": "owner"},
                }
            case "repos/owner/repo/issues?state=open&per_page=100":
                return [[{"state": "open", "number": 7, "html_url": existing_url, "user": {"login": "owner"}}]]
            case "repos/owner/repo/pulls?state=open&per_page=100":
                return [[{"state": "open", "number": 8, "html_url": proposal_url, "user": {"login": "external"}}]]
            case "repos/owner/repo/pulls/8/files?per_page=100":
                return [[{"filename": "test.py"}]]
            case _:
                pytest.fail(f"想定外の照会: {command}")

    _forge_responses(monkeypatch, response, [])
    assert _invoke_alert_cli(repo) == 0
    git_repository.run_git(other, "pull", "--ff-only")
    assert alerts.existing_github_sources(other, repo_id, entry_type="awi") == {existing_url}
    assert alerts.existing_github_sources(other, repo_id, entry_type="uwi") == {proposal_url}
    assert len(list(entries.iter_entry_paths(other))) == 2


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("save_failure", [False, True])
def test_configured_alerts_continue_after_a_failed_repository(monkeypatch, tmp_path, capsys, save_failure):
    checked = []

    def check_posts(*_args):
        checked.append("posts")
        return True

    monkeypatch.setattr(public_post_alerts, "check", check_posts)
    repo, _ = _prepare_alert_cli(monkeypatch, tmp_path)
    other = git_repository.init_repository(tmp_path / "other", origin="https://github.com/owner/other.git")
    settings = {
        "github.com/owner/repo": {
            "process_loop": True,
            "path": str(repo),
            "branches": ["release", "main"],
            "default_branch": "main",
        },
        "github.com/owner/mismatch": {"process_loop": True, "path": str(repo)},
        "github.com/owner/off": {"process_loop": False, "path": str(repo)},
        "github.com/owner/remote": {"process_loop": True},
        "github.com/owner/other": {"process_loop": True, "path": str(other)},
    }
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: settings)
    calls = []

    def check(_notes, repo_id, _local, *, branch, include_repository_alerts, failures, **_kwargs):
        calls.append((repo_id, branch, include_repository_alerts))
        if save_failure and branch == "main":
            raise subprocess.CalledProcessError(1, ["git", "commit"])
        if branch == "release":
            failures.extend(["CI", "定期実行"])
        return alerts.AlertCheckResult(0, tuple(failures))

    monkeypatch.setattr(alerts, "check_and_submit_alerts", check)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "check-alerts", "--configured-repos"])
    assert result.value.code == 1
    assert calls == [
        ("github.com/owner/repo", "release", False),
        ("github.com/owner/repo", "main", True),
        ("github.com/owner/other", None, True),
    ]
    output = capsys.readouterr()
    assert "github.com/owner/repo" in output.err and "github.com/owner/mismatch" in output.err
    assert "github.com/owner/other" in output.out and "Issue・PR取込=無効" in output.out
    assert "github.com/owner/off" not in output.err and "github.com/owner/remote" not in output.err
    retry = f"atk wi check-alerts --target-repo {shlex.quote(str(repo))} --forge auto"
    assert checked == ["posts"] and "単価表" in output.out
    assert output.err.count(retry) == 1
    if save_failure:
        assert "commit" in output.err
        return
    with pytest.raises(SystemExit) as retried:
        atk.main(shlex.split(retry)[1:])
    assert retried.value.code == 1
    assert calls[3:] == calls[:2]
    assert retry in capsys.readouterr().err
    assert _invoke_alert_cli(repo, "--configured-repos") == 2
    assert len(calls) == 5


@pytest.mark.usefixtures("leaf_git_commands")
def test_configured_alerts_import_enabled_issues_once_across_branches(monkeypatch, tmp_path, capsys):
    repo, notes = _prepare_alert_cli(monkeypatch, tmp_path, mock_notes=False)
    _init_notes_with_origin(notes, tmp_path / "notes.git")
    repo_id = "github.com/owner/repo"
    settings = {
        repo_id: {
            "process_loop": True,
            "path": str(repo),
            "branches": ["release", "main"],
            "default_branch": "main",
            "github_issues": True,
        }
    }
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: settings)
    issue = {"state": "open", "number": 7, "html_url": f"https://{repo_id}/issues/7", "user": {"login": "owner"}}
    calls = []
    _forge_responses(monkeypatch, _github_response(repo_id, issues=[[issue]]), calls)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "check-alerts", "--configured-repos"])
    assert result.value.code == 0
    assert sum("issues?state=open" in " ".join(command) for command in calls) == 1
    assert alerts.existing_github_sources(notes, repo_id, entry_type="awi") == {issue["html_url"]}
    assert "WI投入=1件" in capsys.readouterr().out

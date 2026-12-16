"""スーパーバイザーの自ホスト配布物更新と候補選定を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._atk.loop import (
    dotfiles_update,
    failure_questions,
    orchestrator_status,
    supervisor,
    supervisor_records,
)
from agent_toolkit._atk.loop.message_box_test import NOW, _hosts, _poll_every_step  # noqa: F401
from agent_toolkit._atk.wi import layout

pytestmark = [pytest.mark.usefixtures("agents_server_isolation")]


def _completed(argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def test_select_develop_candidate_skips_unverified_first_attempt(tmp_path: pathlib.Path) -> None:
    tip = "a" * 40
    rerun_only = "b" * 40
    cancelled = "c" * 40
    good = "d" * 40
    not_ancestor = "e" * 40

    runs = [
        {"databaseId": 101, "headSha": not_ancestor, "status": "completed", "conclusion": "success"},
        {"databaseId": 102, "headSha": tip, "status": "in_progress", "conclusion": None},
        {"databaseId": 103, "headSha": rerun_only, "status": "completed", "conclusion": "success"},
        {"databaseId": 104, "headSha": cancelled, "status": "completed", "conclusion": "cancelled"},
        {"databaseId": 105, "headSha": good, "status": "completed", "conclusion": "success"},
    ]
    attempts = {
        102: {"status": "in_progress", "conclusion": None},
        103: {"status": "completed", "conclusion": "failure"},
        104: {"status": "completed", "conclusion": "cancelled"},
        105: {"status": "completed", "conclusion": "success"},
    }
    ancestors = {tip, rerun_only, cancelled, good}

    def fake_run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/develop\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "remote", "get-url"]:
            return _completed(argv, 0, "https://github.com/ak110/dotfiles.git\n")
        if argv[:3] == ["gh", "run", "list"]:
            return _completed(argv, 0, json.dumps(runs))
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            return _completed(argv, 0 if argv[3] in ancestors else 1)
        if argv[:2] == ["gh", "api"] and "/attempts/1" in argv[2]:
            run_id = int(argv[2].split("/runs/")[1].split("/")[0])
            return _completed(argv, 0, json.dumps(attempts[run_id]))
        if "versions" in argv:
            return _completed(argv, 1, "mismatch\n")
        raise AssertionError(f"unexpected command: {argv}")

    result = dotfiles_update.select_candidate(tmp_path, run=fake_run)
    assert result.status == "update"
    assert result.branch == "develop"
    assert result.candidate == good


def test_apply_update_runs_once_per_candidate_and_skips_when_no_candidate(tmp_path: pathlib.Path) -> None:
    candidate = "f" * 40
    update_calls: list[list[str]] = []

    def fake_run(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/master\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, 0, f"{candidate}\n")
        if "versions" in argv:
            return _completed(argv, 1, "outdated\n")
        if argv[0] == "update-dotfiles":
            update_calls.append(argv)
            return _completed(argv, 1, stderr="update error\n")
        raise AssertionError(f"unexpected command: {argv}")

    attempted: set[str] = set()
    first = dotfiles_update.apply_update(tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles")
    assert first.status == "failed"
    assert first.candidate == candidate
    assert update_calls == [["update-dotfiles", "--published-head", candidate]]

    attempted.add(candidate)
    second = dotfiles_update.apply_update(tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles")
    assert second.status == "failed"
    assert len(update_calls) == 1

    def fake_no_candidate(argv: list[str], cwd: pathlib.Path, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, 0, "origin/develop\n")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv, 0)
        if argv[:3] == ["git", "remote", "get-url"]:
            return _completed(argv, 0, "https://github.com/ak110/dotfiles.git\n")
        if argv[:3] == ["gh", "run", "list"]:
            return _completed(argv, 0, "[]")
        raise AssertionError(f"unexpected command: {argv}")

    third = dotfiles_update.apply_update(tmp_path, attempted=set(), run=fake_no_candidate, command="update-dotfiles")
    assert third.status == "no_candidate"
    assert len(update_calls) == 1


@pytest.mark.parametrize(
    ("update_result", "expect_uwi", "expected_snippet"),
    [
        (
            dotfiles_update.UpdateResult("updated", candidate="1" * 40, branch="develop", reason="候補111111111111へ更新した"),
            False,
            "",
        ),
        (
            dotfiles_update.UpdateResult("failed", candidate="2" * 40, branch="develop", reason="update-dotfilesが終了1で失敗"),
            True,
            "配布物の自動更新に失敗しました",
        ),
        (
            dotfiles_update.UpdateResult(
                "no_candidate", branch="develop", reason="初回のCIが完了・成功した公開候補が見つからない"
            ),
            True,
            "取り込める新しい配布物の候補がありません",
        ),
    ],
)
def test_supervisor_launch_failure_triggers_distribution_update(
    hosts,
    monkeypatch: pytest.MonkeyPatch,
    update_result: dotfiles_update.UpdateResult,
    expect_uwi: bool,
    expected_snippet: str,
) -> None:
    (host,) = hosts("local")
    ops = host.ops
    recover_calls: list[set[str]] = []
    opened: list[str] = []

    def fake_recover(attempted: set[str]) -> dotfiles_update.UpdateResult:
        recover_calls.append(set(attempted))
        return update_result

    def fake_open(proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        name = failure_questions.open_question(host.notes, proposal, title, context=context)
        opened.append(name)
        return name

    monkeypatch.setattr(ops, "recover_distribution", fake_recover, raising=False)
    monkeypatch.setattr(ops, "open_failure", fake_open)

    loop = supervisor.Supervisor(host.directory, ops, box=host.notes)
    loop._failure_continues(NOW, "launch", "起動", "failed", auth={"kind": "none", "engines": []})
    assert recover_calls == []
    loop._failure_continues(
        NOW + supervisor_records.FAILURE_NOTICE_SECONDS,
        "launch",
        "起動",
        "failed",
        auth={"kind": "none", "engines": []},
    )
    assert len(recover_calls) == 1
    assert bool(opened) is expect_uwi
    if expect_uwi:
        body = layout.entry_path(host.notes, opened[0]).read_text(encoding="utf-8")
        assert expected_snippet in body
        assert "復旧のために操作する必要はありません" not in body
        waits = orchestrator_status.launch_waits(
            {
                "distribution_update_status": loop.state.distribution_update_status,
            }
        )
        assert any("配布物" in item for item in waits)
    else:
        assert loop.state.distribution_update_attempted == ["1" * 40]
        assert loop.state.distribution_update_status is not None
        assert loop.state.distribution_update_status["status"] == "updated"
        assert orchestrator_status.launch_waits({"distribution_update_status": loop.state.distribution_update_status}) == []


def test_dotfiles_candidate_cli_reports_failure_on_stderr(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse  # noqa: PLC0415

    from agent_toolkit._atk.loop import cli as loop_cli  # noqa: PLC0415

    args = argparse.Namespace(repo=tmp_path, no_fetch=True, no_versions=True, json=False)
    assert loop_cli.cmd_dotfiles_candidate(args) == 1
    captured = capsys.readouterr()
    assert "状態: error" in captured.out
    assert "失敗: " in captured.err
    assert "次の操作: " in captured.err

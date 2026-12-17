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


def _mismatch(*_args: object) -> dotfiles_update._VersionResult:  # noqa: SLF001
    return dotfiles_update._VersionResult("mismatch", 0, "不一致")  # noqa: SLF001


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
        raise AssertionError(f"unexpected command: {argv}")

    result = dotfiles_update.select_candidate(
        tmp_path,
        run=fake_run,
        version_probe=_mismatch,
    )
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
        if argv[0] == "update-dotfiles":
            update_calls.append(argv)
            return _completed(argv, 1, stderr="update error\n")
        raise AssertionError(f"unexpected command: {argv}")

    attempted: set[str] = set()
    first = dotfiles_update.apply_update(
        tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles", version_probe=_mismatch
    )
    assert (first.status, first.versions) == ("failed", "mismatch")
    assert first.candidate == candidate
    assert update_calls == [["update-dotfiles", "--published-head", candidate]]

    attempted.add(candidate)
    second = dotfiles_update.apply_update(
        tmp_path, attempted=attempted, run=fake_run, command="update-dotfiles", version_probe=_mismatch
    )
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
    assert (third.status, third.selection) == ("no_candidate", "no_candidate")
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


@pytest.mark.parametrize(
    "case", ["nonzero", "empty", "wrong-oid", "wrong-branch", "wrong-checkout", "duplicate", "complex", "timeout", "launch"]
)
def test_version_error_does_not_start_the_updater(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    published = "a" * 40
    mismatch = {"status": "mismatch", "published": published, "branch": "master", "checkout": str(tmp_path.resolve())}

    def failed_probe(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if case == "timeout":
            raise subprocess.TimeoutExpired("fixture", 1)
        if case == "launch":
            raise OSError("fixture")
        stdout = {
            "nonzero": json.dumps(mismatch),
            "empty": "",
            "wrong-oid": json.dumps({**mismatch, "published": "b" * 40}),
            "wrong-branch": json.dumps({**mismatch, "branch": "develop"}),
            "wrong-checkout": json.dumps({**mismatch, "checkout": str(tmp_path / "other")}),
            "duplicate": json.dumps(mismatch)[:-1] + ', "status": "mismatch"}',
            "complex": json.dumps({**mismatch, "status": ["mismatch"]}),
        }[case]
        return _completed([], int(case == "nonzero"), stdout)

    def git_only(argv: list[str], _cwd: pathlib.Path, _timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, stdout="origin/master")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, stdout=published)
        raise AssertionError(argv)

    monkeypatch.setattr(dotfiles_update.children, "atk", failed_probe)
    selection = dotfiles_update.select_candidate(tmp_path, run=git_only)
    assert selection.status == "error" and selection.candidate == published and selection.reason
    assert dotfiles_update.apply_update(tmp_path, attempted=set(), command="never", run=git_only).status == "no_candidate"


def test_updater_exit_and_failed_post_probe_remain_distinct(tmp_path: pathlib.Path) -> None:
    published = "a" * 40
    calls: list[str] = []
    probes = iter(
        [
            _mismatch(),
            dotfiles_update._VersionResult("error", 1, "合成した版照合の失敗"),  # noqa: SLF001
        ]
    )

    def fake_run(argv: list[str], _cwd: pathlib.Path, _timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _completed(argv, stdout="origin/master")
        if argv[:2] == ["git", "fetch"]:
            return _completed(argv)
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            return _completed(argv, stdout=published)
        assert argv == ["fixture-update", "--published-head", published]
        calls.append(argv[0])
        return _completed(argv)

    def probe(_repo: pathlib.Path, candidate: str, branch: str) -> dotfiles_update._VersionResult:  # noqa: SLF001
        assert (candidate, branch) == (published, "master")
        return next(probes)

    result = dotfiles_update.apply_update(
        tmp_path, attempted=set(), run=fake_run, version_probe=probe, command="fixture-update"
    )
    assert calls == ["fixture-update"]
    assert result.status == "updated" and result.exit_code == 0
    assert result.versions_exit_code == 1 and "合成した版照合の失敗" in result.reason
    assert "・一致" not in result.reason

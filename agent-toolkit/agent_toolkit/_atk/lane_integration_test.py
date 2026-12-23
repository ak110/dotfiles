"""lane integrationの契約を検証する。"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

import pytest
from pyfltr.command import execution_slot

from agent_toolkit._atk import (
    lane,
    lane_integration,
    lane_integration_input,
    lane_integration_steps,
    lane_records,
    run_script,
)
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
    _verify_with,
)
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, allow_lanes, hold_leases, lane_wi

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_project_verification_can_check_saved_success_without_claiming_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = '[tool.agent-toolkit.lane-integration]\nverification = ["checker"{}]\n'
    repo = git_repository.init_repository(tmp_path / "repo", files={"pyproject.toml": policy.format("")}, commit_message="基点")
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    assert lane_integration_steps.project_verification(repo, base, base) == [(["checker", base], True)]
    (repo / "pyproject.toml").write_text(policy.format(', "--verification-manages-slot"'), encoding="utf-8")
    candidate = git_repository.commit_all(repo, "担当が再実行時に実行枠を取る")

    launches = []

    def command(_record, _state, key, argv, cwd, *, timeout, shared_slot=None, narrow_from=None):
        launches.append((key, argv, cwd, timeout, shared_slot))

    monkeypatch.setattr(lane_integration_steps, "integration_command", command)
    required = lane_integration_steps.project_verification(repo, base, candidate)
    assert required == [(["checker", "--verification-manages-slot", base], False)]
    state = {"completed": []}
    lane_integration_steps.verify({}, state, required, repo, prefix="verification-project")
    lane_integration_steps.verify({}, state, [(["given"], True)], repo, prefix="verification")
    lane_integration_steps.verify({}, state, [(["git", "diff", "--check", base, "HEAD"], True)], repo, prefix="verification")
    assert launches == [
        ("verification-project-0", ["checker", "--verification-manages-slot", base], repo, None, False),
        ("verification-0", ["given"], repo, None, True),
        ("verification-0", ["git", "diff", "--check", base, "HEAD"], repo, None, False),
    ]


def test_project_verification_rechecks_external_input_before_fast_forward(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    config = tmp_path / "external.toml"
    config.write_text("pass", encoding="utf-8")
    monkeypatch.setenv("PYFLTR_GLOBAL_CONFIG", str(config))
    checker = [
        sys.executable,
        "-c",
        "from pathlib import Path; import os; "
        "raise SystemExit(0 if Path(os.environ['PYFLTR_GLOBAL_CONFIG']).read_text(encoding='utf-8') == 'pass' else 9)",
    ]
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(checker) + "\n", encoding="utf-8"
    )
    head = git_repository.commit_all(worktree, "必須検証のある候補")
    args = _integration_args(record, repo, head, "--run-verification")
    with monkeypatch.context() as interrupted:
        interrupted.setattr(lane_integration, "_update_target", lambda *_args: {"expected": base, "actual": base})
        code, state, stderr = _invoke(capsys, *args)
    assert code == 1 and state["phase"] == "verified", stderr
    assert state["results"]["verification-project-0"]["child_exit_code"] == 0
    config.write_text("fail", encoding="utf-8")

    code, state, stderr = _invoke(capsys, *args)

    assert code == 2 and state["failed_step"] == "verification-project-0", stderr
    assert state["results"]["verification-project-0"]["child_exit_code"] == 9
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == base


def test_verify_command_runs_only_builtin_diff_check_without_slot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", files={"tracked": "base\n"}, commit_message="基点")
    (repo / "tracked").write_text("changed \n", encoding="utf-8")
    monkeypatch.chdir(repo)

    class UnexpectedSlot(Exception):
        pass

    def hold(*_args, **_kwargs):
        raise UnexpectedSlot

    monkeypatch.setattr(execution_slot, "hold", hold)
    script_args = ["--", "git", "diff", "--check", "HEAD"]
    assert run_script.dispatch(argparse.Namespace(script_name="verify-command", script_args=script_args)) != 0
    result = json.loads(capsys.readouterr().out)
    saved = json.loads(pathlib.Path(result["record_path"]).read_text(encoding="utf-8"))
    assert saved["timing"]["slot_waits"] is None
    assert saved["verification_inputs"] is None
    assert "tracked:1:" in pathlib.Path(result["stdout_path"]).read_text(encoding="utf-8")

    for argv in ([*script_args, "--stat"], ["--", sys.executable, "-m", "pytest", "some_test.py"]):
        with pytest.raises(UnexpectedSlot):
            run_script.dispatch(argparse.Namespace(script_name="verify-command", script_args=argv))


def test_stash_header_does_not_hide_worktree_changes(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    path = repo / "tracked.txt"
    path.write_text("基点", encoding="utf-8")
    git_repository.commit_all(repo, "基点")
    git_repository.run_git(repo, "config", "status.showStash", "true")
    git_repository.run_git(repo, "update-ref", "--create-reflog", "refs/stash", "HEAD")
    assert git_repository.git_output(repo, "status", "--porcelain=v2", "-z") == "# stash 1\0"
    assert not lane_integration_input.has_worktree_changes(repo)

    path.write_text("未保存の変更", encoding="utf-8")
    assert lane_integration_input.has_worktree_changes(repo)
    git_repository.run_git(repo, "add", "--", path.name)
    assert lane_integration_input.has_worktree_changes(repo)
    git_repository.commit_all(repo, "変更")
    assert not lane_integration_input.has_worktree_changes(repo)
    (repo / "# stash 1").touch()
    assert lane_integration_input.has_worktree_changes(repo)


@pytest.mark.cpu_limit(4.0, reason="別リポジトリと複数所有の登録・拒否および実Git統合後の候補内容を確かめる。")
def test_integrate_uses_registered_composed_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    source = pathlib.Path(record["worktree"])
    (source / "work.txt").write_text("成果", encoding="utf-8")
    source_head = git_repository.commit_all(source, "成果")
    allow_lanes(monkeypatch, 3)
    code, candidate, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, lane_id="lane-02")
    assert code == 0, stderr
    tree = pathlib.Path(candidate["worktree"])
    git_repository.run_git(tree, "merge", "--ff-only", source_head)
    (tree / "composed.txt").write_text("合成", encoding="utf-8")
    head = git_repository.commit_all(tree, "合成")
    target_base = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, _, stderr = _invoke(
        capsys, *_integration_args(record, repo, source_head), "--candidate-record", candidate["record_path"]
    )
    assert code != 0 and "現在HEADがレビュー対象HEADと一致しない" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    unrelated = git_repository.init_repository(tmp_path / "other", initial_branch="main", commit_message="別のリポジトリ")
    leased_wi = "20261023-000000-009.md"
    hold_leases(monkeypatch, {leased_wi: "another-owner"})
    for candidate_repo, allocation, rejection in (
        (unrelated, ("--wi", lane_wi("lane-03")), "リポジトリ"),
        (repo, ("--wi", leased_wi), "別の会話が所有して処理中"),
    ):
        monkeypatch.setenv(lane.SESSION_ENV, "another-owner")
        code, foreign, stderr = _invoke(
            capsys, "create", "--repo", str(candidate_repo), "--base-branch", "main", "--lane", "lane-03", *allocation
        )
        assert code == 0, stderr
        with monkeypatch.context() as origin:
            origin.setenv(lane.SESSION_ENV, "lane-test-session")
            code, _, stderr = _invoke(
                capsys, *_integration_args(record, repo, head), "--candidate-record", foreign["record_path"]
            )
        assert code != 0 and rejection in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    session_registry.publish("candidate-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tree))
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head), "--candidate-record", candidate["record_path"])
    assert code != 0 and "書込所有に含まれない担当が稼働中" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    code, result, stderr = _invoke(
        capsys,
        *_integration_args(record, repo, head),
        "--candidate-record",
        candidate["record_path"],
        "--writer-session",
        "candidate-writer",
        *_verify_with(["git", "diff", "--check", target_base, "HEAD"]),
    )
    assert code == 0 and result["integrated_head"] == head, stderr
    assert (repo / "composed.txt").read_text(encoding="utf-8") == "合成"
    assert git_repository.git_output(source, "rev-parse", "HEAD") == source_head
    verification = json.loads(pathlib.Path(result["results"]["verification-0"]["record_path"]).read_text(encoding="utf-8"))
    assert verification["timing"]["slot_waits"] is None
    assert verification["verification_inputs"] is None


@pytest.mark.cpu_limit(5.0, reason="実Gitの統合・途中停止・同じ入力での再試行・回収の状態列を通す。")
def test_integrate_resumes_finalization_and_can_be_deleted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    _integration_setup(tmp_path, monkeypatch, repo)
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, lane_id="lane-03")
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("修正", encoding="utf-8")
    head = git_repository.commit_all(worktree, "修正")
    wi = lane_wi("lane-03")
    notes = tmp_path / "notes"
    finished = wi_entry_files.entry_path(notes, "20261023-000000-001.md", state="adopted").read_text(encoding="utf-8")
    wi_entry_files.entry_path(notes, wi, state="adopted").write_text(finished, encoding="utf-8")
    git_repository.run_git(repo, "config", "status.showStash", "true")
    git_repository.run_git(repo, "update-ref", "--create-reflog", "refs/stash", "HEAD")
    args = _integration_args(record, repo, head)
    save = lane_records.save

    def interrupt_finalization(path: pathlib.Path, value: dict[str, Any]) -> None:
        if value.get("integration", {}).get("phase") == "finalized":
            raise OSError("最終化の保存失敗")
        save(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(lane_records, "save", interrupt_finalization)
        code, _, stderr = _invoke(capsys, *args)
    assert code != 0 and "最終化の保存失敗" in stderr
    record_path = pathlib.Path(record["record_path"])
    assert json.loads(record_path.read_text(encoding="utf-8"))["integration"]["phase"] == "git-integrated"
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    reflog = git_repository.git_output(repo, "reflog", "show", "--format=%H")

    for _ in range(2):
        code, result, stderr = _invoke(capsys, *args)
        assert code == 0, stderr
        assert result["phase"] == "finalized" and result["integrated_head"] == head
        assert lane_records.allocation(json.loads(record_path.read_text(encoding="utf-8")))["integrated"] is True
    assert git_repository.git_output(repo, "reflog", "show", "--format=%H") == reflog
    code, result, stderr = _invoke(capsys, "delete")
    assert code == 0 and not result.get("retained"), stderr
    assert not worktree.exists()

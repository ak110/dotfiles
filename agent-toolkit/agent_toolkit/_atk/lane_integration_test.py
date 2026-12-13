"""lane integrationの契約を検証する。"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pyfltr.command import execution_slot

from agent_toolkit._atk import (
    lane,
    lane_integration,
    lane_integration_input,
    lane_integration_steps,
    lane_records,
    run_command,
    run_script,
)
from agent_toolkit._common import session_registry
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _cleanup_integration_manifest,
    _integration_args,
    _integration_selection,
    _merged_integration,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _create_args, _create_in, _invoke, _selection, allow_lanes, hold_leases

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
    state = {"input": {"manifest": {}}, "completed": []}
    lane_integration_steps.verify({}, state, required, repo, prefix="verification-project", reuse_records=False)
    lane_integration_steps.verify({}, state, [["legacy"]], repo)
    lane_integration_steps.verify({}, state, [["git", "diff", "--check", base, "HEAD"]], repo)
    assert launches == [
        ("verification-project-0", ["checker", "--verification-manages-slot", base], repo, None, False),
        ("verification-0", ["legacy"], repo, None, True),
        ("verification-0", ["git", "diff", "--check", base, "HEAD"], repo, None, False),
    ]


@pytest.mark.parametrize("source", ["manifest", "previous"])
def test_project_verification_rechecks_external_input_before_fast_forward(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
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
    manifest = _write_empty_finalization_manifest(tmp_path)
    if source == "manifest":
        observed, code, failure = run_command.execute([*checker, base], worktree, 30)
        assert code == 0 and failure is None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.write_text(json.dumps({**data, "verification_records": [observed["record_path"]]}), encoding="utf-8")
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    if source == "previous":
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


@pytest.mark.parametrize(
    ("planned", "mixed", "handed_off", "late", "expand_manifest"),
    [
        (False, False, False, False, False),
        (True, False, False, False, False),
        (False, True, False, False, False),
        (True, False, True, False, False),
        (True, False, False, True, False),
        (True, False, False, True, True),
    ],
)
@pytest.mark.cpu_limit(
    5.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大2.572秒。"
)
def test_integrate_public_lifecycle(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    planned: bool,
    mixed: bool,
    handed_off: bool,
    late: bool,
    expand_manifest: bool,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    done = "20261023-000000-001.md"
    pending = ["20261023-000000-002.md", "20261023-000000-003.md"] if mixed or handed_off else []
    if mixed:
        pending[0] = "20261022-000000-001.md"
    if pending:
        document = yaml.safe_load(selected.read_text(encoding="utf-8"))
        document["追加WI"] = pending
        notes = selected.parent / "notes"
        for wi in pending:
            document["選定"].append(dict(document["選定"][0], WI=wi))
            wi_entry_files.entry_path(notes, wi, state="processing").write_bytes(
                wi_entry_files.entry_path(notes, done, state="processing").read_bytes()
            )
        if handed_off:
            document["選定"][1]["公開後の観測担当"] = "統括"
            document["選定"][2]["再開位置"] = "反映後の観測だけが残る（再開記録: AWI本文、計画: 計画なし）"
        selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("成果", encoding="utf-8")
    git_repository.commit_all(worktree, "成果")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    notes = selected.parent / "notes"
    manifest = tmp_path / "integration.json"
    saved = tmp_path / "saved-plan"
    argv = [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).open('x').close()", str(saved)]
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": "plan.md", "commands": [argv]}] if planned else [],
                "wis": [{"name": name, "commands": []} for name in [done, *pending[int(handed_off) :]]],
                **({"processed_wis": [done]} if mixed else {}),
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    args = _integration_args(record, repo, manifest, head)
    late_wi = "20261023-000000-004.md"
    if late:
        execute = lane_integration_steps.integration_command

        def interrupt(_record, state, key, *_args, **_kwargs):
            assert key.startswith("plans:")
            assert state["phase"] == "git-integrated"
            if expand_manifest:
                execute(_record, state, key, *_args, **_kwargs)
            document = yaml.safe_load(selected.read_text(encoding="utf-8"))
            document["選定"].append(dict(document["選定"][0], WI=late_wi))
            document["追加WI"] = [late_wi]
            wi_entry_files.entry_path(notes, late_wi, state="processing").write_bytes(
                wi_entry_files.entry_path(notes, done, state="processing").read_bytes()
            )
            selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
            raise ValueError("選定追加後の中断")

        with monkeypatch.context() as after_git:
            after_git.setattr(lane_integration_steps, "integration_command", interrupt)
            code, _, stderr = _invoke(capsys, *args)
        assert code != 0 and "選定追加後の中断" in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
        if expand_manifest:
            expanded = json.loads(manifest.read_text(encoding="utf-8"))
            expanded["wis"].insert(0, {"name": late_wi, "commands": [argv]})
            expanded["processed_wis"] = [done]
            manifest.write_text(json.dumps(expanded), encoding="utf-8")
            code, _, stderr = _invoke(capsys, *args)
            assert code != 0 and "統合途中の入力が異なる" in stderr
            assert saved.exists()
            expanded["wis"][0]["commands"] = []
            manifest.write_text(json.dumps(expanded), encoding="utf-8")
    if handed_off:
        correct = manifest.read_text(encoding="utf-8")
        missing = json.loads(correct)
        missing["wis"].pop()
        manifest.write_text(json.dumps(missing), encoding="utf-8")
        code, _, stderr = _invoke(capsys, *args)
        assert code != 0 and "WI集合" in stderr
        manifest.write_text(correct, encoding="utf-8")
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    assert result["phase"] == "finalized" and result["integrated_head"] == head
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "成果"
    assert saved.exists() is planned
    record_path = pathlib.Path(record["record_path"])
    previous = json.loads(record_path.read_text(encoding="utf-8")).get("previous_integration")
    code, repeated, stderr = _invoke(capsys, *args)
    assert code == 0 and repeated["completed"] == result["completed"], stderr
    stored = json.loads(record_path.read_text(encoding="utf-8"))
    assert stored.get("previous_integration") == previous
    rows = yaml.safe_load(selected.read_text(encoding="utf-8"))["選定"]
    assert [row["WI"] for row in rows if row.get("統合状態") == "統合済み"] == ([done, pending[1]] if handed_off else [done])
    assert lane_records.allocation(dict(stored))["integrated"] is not (mixed or late)
    if late:
        assert rows[-1]["WI"] == late_wi and "統合状態" not in rows[-1]
        assert stored["processed_wis"] == [done]
        assert stored["wis"] == [done, late_wi]
        return
    if handed_off:
        assert rows[1]["公開後の観測担当"] == "統括"
        assert "統合状態" not in rows[1]
        assert stored["wis"] == [done, pending[1]]
        selected.unlink()
        code, after_loss, stderr = _invoke(capsys, *args)
        assert code == 0 and after_loss["phase"] == "finalized", stderr
    if mixed:
        assert stored["processed_wis"] == [done]
        selected.unlink()
        assert lane_records.allocation(dict(stored))["integrated"] is False
        # 未処置のWIを処理中の会話がある間は、統合済みのbranchでも回収しない。  pyfltr: allow-comment
        leases = hold_leases(monkeypatch, dict.fromkeys(pending, "pending-owner"))
        code, held, stderr = _invoke(capsys, "delete")
        assert code == 1 and "割当のWIが処理中" in held["retained"][0]["reason"], stderr
        remaining = json.loads(manifest.read_text(encoding="utf-8"))
        remaining["processed_wis"] = pending
        manifest.write_text(json.dumps(remaining), encoding="utf-8")
        code, final, stderr = _invoke(capsys, *args, "--session-id", "pending-owner")
        assert code == 0, stderr
        final_record = json.loads(record_path.read_text(encoding="utf-8"))
        assert lane_records.allocation(final_record)["integrated"] is True, final_record
        leases.clear()
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr


def test_stash_header_does_not_hide_worktree_changes(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    path = repo / "tracked.txt"
    path.write_text("基点", encoding="utf-8")
    git_repository.commit_all(repo, "基点")
    git_repository.run_git(repo, "config", "status.showStash", "true")
    git_repository.run_git(repo, "update-ref", "--create-reflog", "refs/stash", "HEAD")
    # Git 2.34.1 はstash件数をporcelain v2には出さない。  pyfltr: allow-comment
    assert git_repository.git_output(repo, "status", "--porcelain=v2", "-z") in ("", "# stash 1\0")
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
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    source = pathlib.Path(record["worktree"])
    (source / "work.txt").write_text("成果", encoding="utf-8")
    source_head = git_repository.commit_all(source, "成果")
    allow_lanes(monkeypatch, 3)
    code, candidate, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    tree = pathlib.Path(candidate["worktree"])
    git_repository.run_git(tree, "merge", "--ff-only", source_head)
    (tree / "composed.txt").write_text("合成", encoding="utf-8")
    head = git_repository.commit_all(tree, "合成")
    manifest = tmp_path / "integration.json"
    target_base = git_repository.git_output(repo, "rev-parse", "HEAD")
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": "plan.md", "commands": [[sys.executable, "-c", "pass"]]}],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [["git", "diff", "--check", target_base, "HEAD"]],
            }
        ),
        encoding="utf-8",
    )
    code, _, stderr = _invoke(
        capsys, *_integration_args(record, repo, manifest, source_head), "--candidate-record", candidate["record_path"]
    )
    assert code != 0 and "現在HEADがレビュー対象HEADと一致しない" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    unrelated = git_repository.init_repository(tmp_path / "other", initial_branch="main", commit_message="別のリポジトリ")
    leased_wi = "20261023-000000-009.md"
    hold_leases(monkeypatch, {leased_wi: "another-owner"})
    for candidate_repo, allocation, rejection in (
        (unrelated, ("--selection-file", str(selected)), "リポジトリ"),
        (repo, ("--wi", leased_wi), "別の会話がリース中"),
    ):
        monkeypatch.setenv(lane.SESSION_ENV, "another-owner")
        code, foreign, stderr = _invoke(
            capsys, "create", "--repo", str(candidate_repo), "--base-branch", "main", "--lane", "lane-03", *allocation
        )
        assert code == 0, stderr
        with monkeypatch.context() as origin:
            origin.setenv(lane.SESSION_ENV, "lane-test-session")
            code, _, stderr = _invoke(
                capsys, *_integration_args(record, repo, manifest, head), "--candidate-record", foreign["record_path"]
            )
        assert code != 0 and rejection in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    monkeypatch.setenv(lane.SESSION_ENV, "lane-test-session")
    session_registry.publish("candidate-writer", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tree))
    code, _, stderr = _invoke(
        capsys, *_integration_args(record, repo, manifest, head), "--candidate-record", candidate["record_path"]
    )
    assert code != 0 and "書込所有に含まれない担当が稼働中" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_base
    code, result, stderr = _invoke(
        capsys,
        *_integration_args(record, repo, manifest, head),
        "--candidate-record",
        candidate["record_path"],
        "--writer-session",
        "candidate-writer",
        "--run-verification",
    )
    assert code == 0 and result["integrated_head"] == head, stderr
    assert (repo / "composed.txt").read_text(encoding="utf-8") == "合成"
    assert git_repository.git_output(source, "rev-parse", "HEAD") == source_head
    verification = json.loads(pathlib.Path(result["results"]["verification-0"]["record_path"]).read_text(encoding="utf-8"))
    assert verification["timing"]["slot_waits"] is None
    assert verification["verification_inputs"] is None


@pytest.mark.cpu_limit(5.0, reason="実Gitの統合・途中停止・同じ入力での再試行・回収の状態列を通す。")
def test_integrate_unlisted_ci_lane_resumes_finalization_and_can_be_deleted(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _integration_selection(selected, monkeypatch, repo)
    original = selected.read_bytes()
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-03")
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("修正", encoding="utf-8")
    head = git_repository.commit_all(worktree, "修正")
    git_repository.run_git(repo, "config", "status.showStash", "true")
    git_repository.run_git(repo, "update-ref", "--create-reflog", "refs/stash", "HEAD")
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [], "verification": []}), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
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
    assert selected.read_bytes() == original

    for _ in range(2):
        code, result, stderr = _invoke(capsys, *args)
        assert code == 0, stderr
        assert result["phase"] == "finalized" and result["integrated_head"] == head
        assert lane_records.allocation(json.loads(record_path.read_text(encoding="utf-8")))["integrated"] is True
    assert git_repository.git_output(repo, "reflog", "show", "--format=%H") == reflog
    assert selected.read_bytes() == original
    code, result, stderr = _invoke(capsys, "delete")
    assert code == 0 and not result.get("retained"), stderr
    assert not worktree.exists()


def test_processed_wis_uses_explicit_names_without_interpreting_argv() -> None:
    rows: list[dict[str, Any]] = [
        {"name": "done.md", "commands": [["atk", "wi", "adopt", "--note=確認済み", "done"]]},
        {"name": "rejected.md", "commands": [["echo", "wi", "reject", "--if-inbox", "rejected"]]},
        {"name": "partial.md", "commands": [["atk", "wi", "edit", "partial.md"]]},
        {"name": "new.md", "commands": []},
    ]
    assert lane_integration_input.processed_wis({"wis": rows}) == [row["name"] for row in rows]
    assert lane_integration_input.processed_wis({"wis": rows, "processed_wis": ["done.md"]}) == ["done.md"]
    assert lane_integration_input.processed_wis({"wis": rows, "processed_wis": []}) == []


@pytest.mark.parametrize(
    ("completed", "diagnostic"),
    [([], "Git統合後は処置済みWIを変更できない"), (["selection-mark"], "記録済みの処置済みWIは変更できない")],
)
def test_cannot_amend_processed_wis_after_git_integration(completed: list[str], diagnostic: str) -> None:
    rows = [{"name": "done.md", "commands": []}, {"name": "pending.md", "commands": []}]
    base = {"reviewed_head": "a" * 40, "target": "repo", "branch": "main", "no_merge": False}
    old = {**base, "manifest": {"plans": [], "wis": rows, "processed_wis": ["done.md"]}}
    new = {**base, "manifest": {"plans": [], "wis": rows, "processed_wis": ["pending.md"]}}
    state = {"phase": "git-integrated", "completed": completed, "input": old}
    with pytest.raises(ValueError, match=diagnostic):
        lane_integration_input.amend_finalization(state, new, "new-digest")


def test_amend_finalization_ignores_removed_revisions_and_timeout() -> None:
    rows = [{"name": "done.md", "commands": []}]
    base = {"reviewed_head": "a" * 40, "target": "repo", "branch": "main", "no_merge": False}
    old = {**base, "manifest": {"plans": [], "wis": rows, "wi_revisions": {"done.md": "b" * 40}, "verification_timeout": 60}}
    new = {**base, "manifest": {"plans": [], "wis": [{"name": "done.md", "commands": [["atk", "wi", "adopt", "done.md"]]}]}}
    state = {"phase": "git-integrated", "completed": [], "input": old}
    lane_integration_input.amend_finalization(state, new, "new-digest")
    assert state["input"] == new and state["input_digest"] == "new-digest"


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("new_run", [False, True])
def test_integration_and_reuse_protect_dirty_submodules(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], new_run: bool
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    submodule = git_repository.init_repository(tmp_path / "module", files={"tracked": "基準\n"}, commit_message="基準")
    git_repository.run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(submodule), "sub")
    base = git_repository.commit_all(repo, "サブモジュールを登録")
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    git_repository.run_git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")
    (worktree / "feature").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合する成果")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    old_start = record["lane_started_at"]
    old_input = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**old_input, "lane_started_at": old_start}), encoding="utf-8")
    integrate_args = _integration_args(record, repo, manifest, head)

    lane_change = worktree / "sub" / "tracked"
    target_change = repo / "sub" / "untracked"
    for tree, change in ((worktree, lane_change), (repo, target_change)):
        change.write_text("未保存\n", encoding="utf-8")
        code, _result, stderr = _invoke(capsys, *integrate_args)
        assert code == 2 and f"統合作業ツリーに未commitまたは未追跡の変更がある: {tree}" in stderr
        assert change.read_text(encoding="utf-8") == "未保存\n"
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
        if change == lane_change:
            change.write_text("基準\n", encoding="utf-8")
        else:
            change.unlink()

    code, integrated, stderr = _invoke(capsys, *integrate_args)
    assert code == 0 and integrated["phase"] == "finalized" and integrated["integrated_head"] == head, stderr
    args = [str(selected), "--reopen-wi", "20261023-000000-001.md", "--output", str(selected), "--work-dir", str(repo)]
    assert run_script.dispatch(argparse.Namespace(script_name="pick-wi-check", script_args=args)) == 0
    capsys.readouterr()

    lane_change.write_text("再開前の未保存\n", encoding="utf-8")
    if new_run:
        next_selection = selected.with_name("next-selection.yaml")
        next_selection.write_bytes(selected.read_bytes())
        selected = next_selection
    create_args = _create_args(repo, selected)
    code, _result, stderr = _invoke(capsys, *create_args)
    assert code == 2 and "未コミット変更" in stderr
    (repo / "other-lane").write_text("次の統合基点\n", encoding="utf-8")
    advanced = git_repository.commit_all(repo, "統合基点を進める")
    code, _result, stderr = _invoke(capsys, *create_args)
    assert code == 2 and "未コミット変更" in stderr
    assert lane_change.read_text(encoding="utf-8") == "再開前の未保存\n"
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == advanced

    lane_change.write_text("基準\n", encoding="utf-8")
    code, reused, stderr = _invoke(capsys, *create_args)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
    assert lane_change.read_text(encoding="utf-8") == "基準\n"

    if new_run:
        assert "integration" not in reused
        assert reused["previous_integration"]["phase"] == "finalized"
        assert reused["lane_started_at"] != old_start
        assert reused["initial_head"] == advanced
        (worktree / "feature").write_text("今回の成果\n", encoding="utf-8")
        current_head = git_repository.commit_all(worktree, "今回の成果")
        started = datetime.datetime.fromisoformat(reused["lane_started_at"])
        manifest.write_text(json.dumps(old_input), encoding="utf-8")
        again = _integration_args(reused, repo, manifest, current_head)
        code, finalized, stderr = _invoke(capsys, *again)
        assert code == 0 and finalized["phase"] == "finalized", stderr
        persisted = json.loads(pathlib.Path(reused["record_path"]).read_text(encoding="utf-8"))
        values = persisted["integration"]["finalization_values"]
        assert persisted["lane_started_at"] == started.isoformat()
        ended = datetime.datetime.fromisoformat(values["completed_at"])
        assert abs(int(values["lane_seconds"]) - (ended - started).total_seconds()) <= 1
        code, retried, stderr = _invoke(capsys, *again)
        assert code == 0 and retried["phase"] == "finalized", stderr
        latest = json.loads(pathlib.Path(reused["record_path"]).read_text(encoding="utf-8"))
        assert latest["integration"]["finalization_values"] == values
    else:
        assert reused["integration"]["phase"] == "finalized"
        assert reused["lane_started_at"] == old_start


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("scenario", ["clean", "dirty", "restart"])
def test_integration_distinguishes_own_gitlink_update_from_child_edit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    name = "sub module"
    source = git_repository.init_repository(tmp_path / "module", files={"tracked": "基準\n"}, commit_message="基準")
    original = git_repository.git_output(source, "rev-parse", "HEAD")
    git_repository.run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(source), name)
    base = git_repository.commit_all(repo, "サブモジュールを登録")
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    git_repository.run_git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レーンの成果")
    (source / "tracked").write_text("次の版\n", encoding="utf-8")
    updated = git_repository.commit_all(source, "子の次の版")
    git_repository.run_git(repo / name, "fetch", "origin")
    git_repository.run_git(repo / name, "checkout", "--detach", updated)
    target = git_repository.commit_all(repo, "統合先で子を更新")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    script = "from pathlib import Path; assert Path('feature').read_text(encoding='utf-8') == '成果'"
    if scenario == "dirty":
        script += f"; Path({name!r}, 'tracked').write_text('未保存', encoding='utf-8')"
    if scenario == "restart":
        counter = tmp_path / "validation-attempt"
        script += (
            f"; counter = Path({str(counter)!r}); n = int(counter.read_text()) if counter.exists() else 0;"
            " counter.write_text(str(n + 1)); raise SystemExit(42 if n < 2 else 0)"
        )
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["verification"] = [[sys.executable, "-c", script]]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert all(
        not git_repository.git_output(tree, "status", "--porcelain=v1", "--ignore-submodules=none") for tree in (worktree, repo)
    )
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    code, result, stderr = _invoke(capsys, *args)

    assert git_repository.git_output(worktree / name, "rev-parse", "HEAD") == original
    assert git_repository.git_output(repo / name, "rev-parse", "HEAD") == updated
    if scenario == "dirty":
        assert code == 2 and "統合作業ツリーに未commitまたは未追跡の変更がある" in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == target
        assert (worktree / name / "tracked").read_text(encoding="utf-8") == "未保存"
    else:
        if scenario == "restart":
            assert code == 2 and "終了42" in stderr
            current = git_repository.git_output(worktree, "rev-parse", "HEAD")
            assert result["phase"] == "verified" and result["old_head"] == head and result["new_head"] == current
            assert result["failed_step"] == "verification-0" and result["completed"] == []
            assert result["record_path"] == record["record_path"] and result["error"] in stderr
            assert result["results"]["verification-0"]["child_exit_code"] == 42
            assert "execution_conditions" not in json.dumps(result)
            args = (*_integration_args(record, repo, manifest, current), "--restart-review", "--run-verification")

            git_repository.run_git(worktree / name, "commit", "--allow-empty", "-m", "別の子HEAD")
            alternate = git_repository.git_output(worktree / name, "rev-parse", "HEAD")
            git_repository.run_git(worktree, "add", "--", name)
            code, _result, stderr = _invoke(capsys, *args)
            assert code == 2 and "未commitまたは未追跡の変更" in stderr
            git_repository.run_git(worktree, "-c", "submodule.recurse=false", "restore", "--staged", "--", name)
            code, _result, stderr = _invoke(capsys, *args)
            assert code == 2 and "終了42" in stderr
            assert git_repository.git_output(repo, "rev-parse", "HEAD") == target
            code, result, stderr = _invoke(capsys, *args)
            assert git_repository.git_output(worktree / name, "rev-parse", "HEAD") == alternate
            args = (*_integration_args(record, repo, manifest, current), "--run-verification")
        assert code == 0 and result["phase"] == "finalized" and "verification-0" in result["completed"], stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == result["integrated_head"]
        assert (repo / "feature").read_text(encoding="utf-8") == "成果"
        code, resumed, stderr = _invoke(capsys, *args)
        assert code == 0 and resumed["phase"] == "finalized", stderr


@pytest.mark.cpu_limit(
    2.5, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.147秒。"
)
def test_integrate_resume_and_preservation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """最終化の途中失敗はGit統合と成功済み保存を繰り返さず、未完了のWI終了から再開する。"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    git_repository.commit_all(worktree, "成果")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    manifest = tmp_path / "integration.json"
    calls, permit = tmp_path / "calls", tmp_path / "permit"
    save = [
        sys.executable,
        "-c",
        "import pathlib,sys;p=pathlib.Path(sys.argv[1]);p.write_text(p.read_text()+'s' if p.exists() else 's')",
        str(calls),
    ]
    terminal = [
        sys.executable,
        "-c",
        "import pathlib,sys;sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 4)",
        str(permit),
    ]
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": "plan.md", "commands": [save]}],
                "wis": [{"name": "20261023-000000-001.md", "commands": [terminal]}],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    args = _integration_args(record, repo, manifest, head)
    code, result, stderr = _invoke(capsys, *args)
    assert code == 2 and "終了4" in stderr
    key = "wis:20261023-000000-001.md:0"
    assert result["phase"] == "git-integrated" and result["failed_step"] == key
    assert result["completed"] == ["verification-skipped", "plans:plan.md:0"] and result["error"] in stderr
    assert result["old_head"] == result["new_head"] == result["integrated_head"] == head
    assert result["record_path"] == record["record_path"]
    assert "execution_conditions" not in json.dumps(result) + stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["integration"]["phase"] == "git-integrated"
    observed = result["results"][key]
    assert observed["child_exit_code"] == 4
    execution = json.loads(pathlib.Path(observed["record_path"]).read_text(encoding="utf-8"))
    assert "execution_conditions" not in stored["integration"]["results"][key]
    assert execution["execution_conditions"]["environment"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert "統合済み" not in selected.read_text(encoding="utf-8")
    permit.touch()
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert calls.read_text(encoding="utf-8") == "s"


def test_integrate_resumes_with_current_launcher_when_old_generation_disappears(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    head = git_repository.commit_all(worktree, "成果")
    manifest = tmp_path / "launcher-integration.json"
    old = tmp_path / "generation-X" / "scripts" / "atk"
    old.parent.mkdir(parents=True)
    old.touch()
    argv = [str(old), "--help"]
    other = [str(old.with_name("other")), "--help"]
    assert lane_integration_steps.expand(record, None, argv) == argv
    assert lane_integration_steps.expand(record, None, other) == other
    payload = {"plans": [], "wis": [{"name": "20261023-000000-001.md", "commands": [argv]}], "verification": []}
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    args = _integration_args(record, repo, manifest, head)
    execute = lane_integration_steps.integration_command

    def stop_before_wi(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            raise ValueError("旧世代終了前の中断")
        execute(*args, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(lane_integration_steps, "integration_command", stop_before_wi)
        code, _, stderr = _invoke(capsys, *args)
    assert code != 0 and "旧世代終了前の中断" in stderr
    old.unlink()
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    assert result["input"]["manifest"] == payload
    assert json.loads(manifest.read_text(encoding="utf-8")) == payload


@pytest.mark.parametrize("condition", ["dirty", "review-head", "foreign-owner", "active-session"])
@pytest.mark.cpu_limit(1.5, reason="実Gitの成果と所有登録で、拒否後のHEADと資源保持を確かめる4阻止条件。所有CPU最大0.533秒。")
def test_integrate_rejects_unreviewed_or_unowned_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    old_head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    git_repository.commit_all(worktree, "成果")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "integration.json"
    manifest.write_text(json.dumps({"plans": [], "wis": [], "verification": []}), encoding="utf-8")
    if condition == "dirty":
        (worktree / "unfinished").touch()
    elif condition == "review-head":
        head = old_head
    elif condition == "foreign-owner":
        # 割当のWIを別の会話がリース中なら、統合を拒否する。  pyfltr: allow-comment
        owner = pathlib.Path(record["record_path"])
        saved = json.loads(owner.read_text(encoding="utf-8"))
        saved.update(selection_file=None, wis=["20261023-000000-001.md"])
        owner.write_text(json.dumps(saved), encoding="utf-8")
        hold_leases(monkeypatch, {"20261023-000000-001.md": "foreign"})
    else:
        session_registry.publish("child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree))
    code, _result, _stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 2
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == old_head
    assert worktree.exists() and pathlib.Path(record["record_path"]).exists()


@pytest.mark.cpu_limit(
    3.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.419秒。"
)
@pytest.mark.parametrize("empty_processed", [False, True])
def test_integrate_additional_wi_uses_current_review_and_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], empty_processed: bool
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "integration.json"
    wis = [{"name": "20261023-000000-001.md", "commands": []}]
    payload = {"plans": [], "wis": wis, "verification": [], **({"processed_wis": []} if empty_processed else {})}
    first_head = ""
    for index in range(2):
        if index:
            document = yaml.safe_load(selected.read_text(encoding="utf-8"))
            document["選定"].append(dict(document["選定"][0], WI="20261023-000000-002.md"))
            document["追加WI"] = ["20261023-000000-002.md"]
            document["レーンの所要時間"][0]["統合状態"] = "未統合"
            selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
            notes = tmp_path / "notes"
            wi_entry_files.entry_path(notes, "20261023-000000-002.md", state="processing").write_bytes(
                wi_entry_files.entry_path(notes, "20261023-000000-001.md", state="processing").read_bytes()
            )
            wis.append({"name": "20261023-000000-002.md", "commands": []})
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        if index and empty_processed:
            code, resumed, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, first_head))
            assert code == 0 and resumed["phase"] == "finalized", stderr
            assert resumed["input"]["manifest"]["wis"] == wis[:1]
        (worktree / f"feature-{index}").write_text("成果", encoding="utf-8")
        head = git_repository.commit_all(worktree, "成果")
        if not index:
            first_head = head
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
        assert code == 0 and result["phase"] == "finalized", stderr
        assert result["input"]["manifest"]["wis"] == wis
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature-0").exists() and (repo / "feature-1").exists()


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.874秒。"
)
def test_integrate_refreshes_publication_before_rewriting(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    remote = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.run_git(repo, "remote", "add", "publication", str(remote))
    worktree = pathlib.Path(record["worktree"])
    (worktree / "published").write_text("公開済み", encoding="utf-8")
    head = git_repository.commit_all(worktree, "公開済み")
    git_repository.run_git(worktree, "push", "publication", record["branch"])
    git_repository.run_git(repo, "update-ref", "-d", f"refs/remotes/publication/{record['branch']}")
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    before = git_repository.commit_all(repo, "先行統合")
    manifest = _write_empty_finalization_manifest(tmp_path)
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--run-verification")
    assert code == 0, stderr
    git_repository.run_git(repo, "merge-base", "--is-ancestor", head, "HEAD")
    git_repository.run_git(repo, "merge-base", "--is-ancestor", before, "HEAD")


@pytest.mark.cpu_limit(
    3.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大1.459秒。"
)
def test_integrate_restarts_after_reviewed_correction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git統合前の検証失敗は記録を残し、是正後の独立コンテキストレビュー入力で公開操作から再開する。"""
    repo, record, manifest, value, _original = _merged_integration(tmp_path, monkeypatch, capsys, failed=True)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("是正済み", encoding="utf-8")
    reviewed = git_repository.commit_all(worktree, "是正")
    value["verification"] = [[sys.executable, "-c", "pass"]]
    manifest.write_text(json.dumps(value), encoding="utf-8")
    args = (*_integration_args(record, repo, manifest, reviewed), "--run-verification")
    code, _result, stderr = _invoke(capsys, *args)
    assert code == 2 and "--restart-review" in stderr
    code, result, stderr = _invoke(capsys, *args, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["previous_integration"]["phase"] == "verified"
    assert "verification-0" in result["completed"]
    assert (repo / "feature").read_text(encoding="utf-8") == "是正済み"


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有thread合計CPUのLinux観測最大0.891秒。"
)
def test_integrate_uses_reviewed_oid_when_branch_advances_before_merge(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "reviewed").write_text("受理済み", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レビュー済み")
    handoff = tmp_path / "handoff.md"
    handoff.touch()
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )
    real_run = lane.git_command.run

    def advancing_run(argv: list[str], cwd: pathlib.Path | None = None, *extra: Any, **kwargs: Any) -> Any:
        if argv[:1] == ["merge"] and cwd == repo:
            (worktree / "unreviewed").write_text("追加の未レビュー成果", encoding="utf-8")
            git_repository.commit_all(worktree, "未レビュー")
        return real_run(argv, cwd, *extra, **kwargs)

    monkeypatch.setattr(lane.git_command, "run", advancing_run)
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and result["integrated_head"] == head, stderr
    assert not (repo / "unreviewed").exists()
    assert (worktree / "unreviewed").exists()


@pytest.mark.parametrize("target_case", ["original", "linked", "not-checked-out", "explicit-wrong"])
def test_integrate_defaults_target_worktree_and_branch_from_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target_case: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    arguments = _integration_args(record, repo, manifest, head)
    branch = record["base_branch"]
    target = repo
    original = git_repository.git_output(repo, "rev-parse", "HEAD")
    if target_case != "original":
        git_repository.run_git(repo, "switch", "-c", "other")
        if target_case != "not-checked-out":
            target = tmp_path / "integration-target"
            git_repository.run_git(repo, "worktree", "add", str(target), branch)
    omitted = [
        value
        for index, value in enumerate(arguments)
        if value not in ("--target-worktree", "--target-branch")
        and arguments[index - 1] not in ("--target-worktree", "--target-branch")
    ]
    code, integrated, stderr = _invoke(capsys, *(arguments if target_case == "explicit-wrong" else omitted))
    if target_case in {"not-checked-out", "explicit-wrong"}:
        assert code == 2 and branch in stderr and "--target-worktree" in stderr, stderr
        if target_case == "explicit-wrong":
            assert str(target) in stderr and "other" in stderr
        assert git_repository.git_output(repo, "rev-parse", branch) == original
        return
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert (target / "feature.txt").read_text(encoding="utf-8") == "成果"


@pytest.mark.parametrize(
    "lock_case", ["released", "persistent", "released-late", "persistent-late", "MERGE_HEAD", "rebase-merge", "index.lock"]
)
def test_integrate_waits_only_for_shared_packed_refs_lock(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lock_case: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    head = git_repository.commit_all(worktree, "成果")
    manifest = _cleanup_integration_manifest(tmp_path, handoff_text="検収済み")
    behavior, _, timing = lock_case.partition("-") if lock_case.endswith("-late") else (lock_case, "", "")
    lock_name = "packed-refs.lock" if behavior in {"released", "persistent"} else lock_case
    lock = pathlib.Path(git_repository.git_output(worktree, "rev-parse", "--path-format=absolute", "--git-path", lock_name))
    initial_target = git_repository.git_output(repo, "rev-parse", "HEAD")
    if timing == "late":
        native_git = lane_records.git

        def lock_during_target_check(tree: pathlib.Path, *argv: str) -> str:
            if tree == repo and argv[-2:] == ("--git-path", "HEAD.lock"):
                lock.touch()
            return native_git(tree, *argv)

        monkeypatch.setattr(lane_records, "git", lock_during_target_check)
    else:
        lock.touch()
    calls: list[float] = []

    def sleep(secs: float) -> None:
        calls.append(secs)
        if behavior == "released":
            lock.unlink()

    monkeypatch.setattr(
        lane_integration_input,
        "time",
        SimpleNamespace(monotonic=lambda: sum(calls), time=lambda: lock.stat().st_mtime + 5.0, sleep=sleep),
    )
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    if behavior == "released":
        assert code == 0 and integrated["phase"] == "finalized", stderr
        assert calls == [lane_integration_input._PACKED_REFS_POLL_SECONDS]
    else:
        assert code == 2 and lock.exists(), stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == initial_target
        if behavior == "persistent":
            assert str(lock) in stderr and "待機 2.00秒" in stderr and "更新から 5.00秒" in stderr
        else:
            assert not calls and f"Gitの中断状態がある: {worktree}: {lock_name}" in stderr

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_records, worktree_usage
from agent_toolkit._atk.wi import lease as wi_lease
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
    _verify_with,
)
from agent_toolkit._testing.lane_support import _create, _invoke, hold_leases, lane_wi


def _write_json(path: pathlib.Path, data: dict[str, Any]) -> pathlib.Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_integrate_skips_verification_by_default_and_runs_only_when_explicit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    marker = tmp_path / "verify-called"
    checker = [sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('1')", str(marker)]
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(checker) + "\n", encoding="utf-8"
    )
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    wi_entry_files.append_observation_resume(tmp_path / "notes", "20261023-000000-001.md", head)
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and result["phase"] == "finalized", stderr
    assert not marker.exists()
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert "verification-skipped" in result["completed"]
    assert "--run-verificationが無い" in result["results"]["verification-skipped"]["skipped"]

    (worktree / "next.txt").write_text("次", encoding="utf-8")
    head2 = git_repository.commit_all(worktree, "追加成果\n\nWI: 20261023-000000-001.md")
    wi_entry_files.append_observation_resume(tmp_path / "notes", "20261023-000000-001.md", head2)
    code, result2, stderr = _invoke(capsys, *_integration_args(record, repo, head2), "--run-verification")
    assert code == 0 and result2["phase"] == "finalized", stderr
    assert marker.exists()
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head2
    assert "verification-skipped" not in result2["completed"]


@pytest.mark.parametrize("exit_code", [None, 0, 9], ids=["nothing-configured", "forced-pass", "forced-fail"])
def test_explicit_project_verification_even_with_force(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], exit_code: int | None
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    if exit_code is not None:
        checker = [sys.executable, "-c", f"raise SystemExit({exit_code})"]
        (worktree / "pyproject.toml").write_text(
            "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(checker) + "\n", encoding="utf-8"
        )
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    wi_entry_files.append_observation_resume(tmp_path / "notes", "20261023-000000-001.md", head)
    options = ["--run-verification", *(["--force"] if exit_code is not None else [])]
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head), *options)
    if exit_code is None:
        assert code == 0 and result["phase"] == "finalized", stderr
        assert "検証の設定もなかった" in result["results"]["verification-skipped"]["skipped"]
        return

    assert "verification-skipped" not in result["completed"]
    assert result["results"]["verification-project-0"]["child_exit_code"] == exit_code
    if exit_code == 0:
        assert code == 0 and result["phase"] == "finalized", stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    else:
        assert code == 2 and result["failed_step"] == "verification-project-0", stderr
        assert result["phase"] != "finalized"
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == base


def test_integrate_stops_on_new_merge_commit_without_run_verification_and_allows_force(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    wi_entry_files.append_observation_resume(tmp_path / "notes", "20261023-000000-001.md", head)
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "先行統合")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 1 and result.get("merge_verification_required"), stderr
    assert stderr.startswith("警告: 統合先をレーンへmergeした") and "\n次の操作: " in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream

    code_retry, retry_result, retry_stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code_retry == 1 and retry_result.get("merge_verification_required"), retry_stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream

    code_fail, _, _ = _invoke(
        capsys, *_integration_args(record, repo, head, *_verify_with([sys.executable, "-c", "raise SystemExit(3)"]))
    )
    assert code_fail == 2
    code_after_fail, after_fail_result, after_fail_stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code_after_fail == 1 and after_fail_result.get("merge_verification_required"), after_fail_stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream

    merged_head = result["merge_verification_required"]
    code, forced, stderr = _invoke(capsys, *_integration_args(record, repo, merged_head), "--force", "--reason", "確認済み")
    assert code == 0 and forced["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == merged_head


def test_resuming_a_merged_lane_with_nothing_to_verify_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """初回と同じく、検証が1つもないmerge後のHEADを`--run-verification`で統合しない。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果\n\nWI: 20261023-000000-001.md")
    wi_entry_files.append_observation_resume(tmp_path / "notes", "20261023-000000-001.md", head)
    (repo / "upstream").write_text("先行統合", encoding="utf-8")
    upstream = git_repository.commit_all(repo, "先行統合")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    merged = result["merge_verification_required"]
    assert code == 1 and merged, stderr

    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, head), "--run-verification")
    assert code == 2 and "統合先の取り込みの後に動かす検証がない" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == upstream

    verification = _verify_with([sys.executable, "-c", "pass"])
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head, *verification))
    assert code == 0 and result["results"]["verification-0"]["child_exit_code"] == 0, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == merged


def test_integrate_force_bypasses_trailer_and_reviewed_head_but_keeps_dirty_tree_guard(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    (worktree / "a.txt").write_text("1", encoding="utf-8")
    first = git_repository.commit_all(worktree, "trailerなしのcommit")
    (worktree / "b.txt").write_text("2", encoding="utf-8")
    second = git_repository.commit_all(worktree, "追加commit")
    (worktree / "dirty.txt").write_text("未保存", encoding="utf-8")
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, first), "--force")
    assert code == 2 and "未commitまたは未追跡の変更" in stderr
    (worktree / "dirty.txt").unlink()

    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, first), "--reason", "理由だけ")
    assert code == 2 and "--reasonは--forceと併せて指定する" in stderr

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, first), "--force", "--reason", "誤判定回避")
    assert code == 0 and result["phase"] == "finalized", stderr
    assert any("付け忘れと見分けられない" in warning for warning in result["bypass_warnings"])
    assert [row["treatment"] for row in result["input"]["wis"]] == ["untouched"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == second


def test_manual_merge_then_report_force_allows_normal_lane_delete(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    wi = "20261023-000000-001.md"
    notes = tmp_path / "notes"
    worktree = pathlib.Path(record["worktree"])
    (worktree / "manual.txt").write_text("手動統合", encoding="utf-8")
    head = git_repository.commit_all(worktree, f"手動統合\n\nWI: {wi}")

    report_path = _write_json(
        tmp_path / "report.json",
        {
            "lane_id": "lane-01",
            "phase": "integrated",
            "head": head,
            "integrated_head": head,
            "summary": "手動統合完了",
            "outcome": {
                "plans": [],
                "adopted": [wi],
                "rejected": [],
                "deferred": [],
                "agent_docs": [],
                "agent_docs_total": [],
            },
        },
    )
    code, _, stderr = _invoke(capsys, "report", "--record", record["record_path"], "--file", str(report_path), "--force")
    assert code == 1 and "integrated_headを含まない" in stderr

    git_repository.run_git(repo, "merge", "--ff-only", head)
    code, _, stderr = _invoke(capsys, "report", "--record", record["record_path"], "--file", str(report_path))
    assert code == 1 and "所有登録の統合が完了していない" in stderr

    code, reported, stderr = _invoke(
        capsys,
        "report",
        "--record",
        record["record_path"],
        "--file",
        str(report_path),
        "--force",
        "--reason",
        "コマンド不具合のため手動統合",
    )
    assert code == 0 and reported["phase"] == "integrated", stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["integration"]["phase"] == "finalized"
    assert stored["treatments"] == {wi: "adopt"}
    assert lane_records.allocation(stored)["integrated"] is True

    wi_entry_files.entry_path(notes, wi, state="processing").unlink()
    monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_kw: None)
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr


@pytest.mark.parametrize("legacy", [False, True])
def test_next_integration_follows_manual_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    """手動の統合を整合させた記録の後も、旧い版の記録を含めて、次の統合の検査を通る。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    record_path = pathlib.Path(record["record_path"])
    (worktree / "manual.txt").write_text("手動統合", encoding="utf-8")
    head = git_repository.commit_all(worktree, "手動統合")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    lists = {"plans": [], "adopted": [lane_wi()], "rejected": [], "deferred": [], "agent_docs": [], "agent_docs_total": []}
    heads = {"head": head, "integrated_head": head}
    report = _write_json(
        tmp_path / "report.json",
        {"lane_id": "lane-01", "phase": "integrated", "summary": "手動統合", "outcome": lists, **heads},
    )
    args = ("report", "--record", str(record_path), "--file", str(report), "--force")
    code, _, stderr = _invoke(capsys, *args)
    assert code == 0, stderr
    if legacy:
        stored = json.loads(record_path.read_text(encoding="utf-8"))
        rows = [{"name": lane_wi(), "commands": [["atk", "wi", "adopt", lane_wi()]]}]
        del stored["integration"]["input"]["wis"], stored["treatments"]
        stored["integration"]["input"]["manifest"] = {
            "plans": [],
            "wis": rows,
            "processed_wis": [lane_wi()],
            "verification": [],
        }
        stored["processed_wis"] = [lane_wi()]
        _write_json(record_path, stored)
    before = record_path.read_bytes()
    code, _, stderr = _invoke(capsys, *args)
    assert code == 0 and record_path.read_bytes() == before, stderr
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and result["phase"] == "finalized", stderr

    (worktree / "next.txt").write_text("次の成果", encoding="utf-8")
    next_head = git_repository.commit_all(worktree, "次の成果")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, next_head), "--check-only")
    assert code == 0 and result["passed"] and result["reviewed_head"] == next_head, stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head


def test_lane_delete_force_releases_corrupted_record_and_keeps_foreign_lease_guard(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    record_path = pathlib.Path(record["record_path"])
    worktree = pathlib.Path(record["worktree"])

    leases = hold_leases(monkeypatch, {"20261023-000000-001.md": "other-session"})
    code, held, stderr = _invoke(capsys, "delete", "--record", str(record_path), "--force", "--reason", "強制回収テスト")
    assert code == 1 and "別の会話が所有して処理中" in held["retained"][0]["reason"], stderr
    leases.clear()

    dirty_file = worktree / "uncommitted.txt"
    dirty_file.write_text("未保存の作業", encoding="utf-8")
    monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_kw: None)
    code, held_dirty, stderr = _invoke(
        capsys, "delete", "--record", str(record_path), "--force", "--reason", "未commit保護テスト"
    )
    assert code == 1 and held_dirty["retained"], stderr
    assert dirty_file.exists()
    dirty_file.unlink()

    record_path.write_text("{broken-json", encoding="utf-8")
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 1 and listed["errors"] and stderr == ""
    code, deleted, stderr = _invoke(capsys, "delete", "--record", str(record_path), "--force", "--reason", "破損登録解放")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert not record_path.exists()
    assert worktree.exists()


def test_lane_delete_force_detach_preserves_unmerged_branch_without_discard(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("未統合成果", encoding="utf-8")
    git_repository.commit_all(worktree, "未統合成果")
    record_path = pathlib.Path(record["record_path"])
    twin_path = record_path.with_name("lane-02.json")
    twin = {**record, "lane": "lane-02", "record_path": str(twin_path), "branch": "other-branch"}
    twin_path.write_text(json.dumps(twin, ensure_ascii=False), encoding="utf-8")
    git_repository.run_git(worktree, "checkout", "--detach", "HEAD")

    monkeypatch.setattr(worktree_usage, "worktree_activity", lambda *_a, **_kw: None)
    code, deleted, stderr = _invoke(capsys, "delete", "--record", str(record_path), "--force", "--reason", "共有登録解除テスト")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr
    assert record["branch"] in lane_records.branches(repo)


def test_wi_force_lease_bypasses_lease_guard_for_individual_transitions_only(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "notes")
    git_repository.init_repository(tmp_path / "repo", files={"README.md": "init\n"})
    wi = "20261023-000000-001.md"
    entry = wi_entry_files.entry_path(notes, wi, state="processing")
    entry.write_text(
        "---\n"
        "type: awi\n"
        "state: processing\n"
        "target_repo: github.com/example/repo\n"
        "lease:\n"
        "  id: foreign-lease-id\n"
        "  acquired: '2026-12-08T00:00:00+00:00'\n"
        "  expires: '2099-12-08T00:00:00+00:00'\n"
        "  host: other-host\n"
        "  session: other-session\n"
        "---\n"
        "# テスト項目\n",
        encoding="utf-8",
    )
    git_repository.commit_all(notes, "add processing wi")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_SESSION_ID", "current-session")
    monkeypatch.setattr(wi_lease, "held", lambda _session, _notes: {})

    with pytest.raises(SystemExit) as denied:
        atk.main(["wi", "hold", wi, "--state", "processing", "--target-repo", "github.com/example/repo", "--user-instruction"])
    assert denied.value.code != 0
    assert "この会話はその所有を持たない" in capsys.readouterr().err

    with pytest.raises(SystemExit) as empty_reason:
        atk.main(
            ["wi", "hold", wi, "--state", "processing", "--target-repo", "github.com/example/repo", "--force-lease", "   "]
        )
    assert empty_reason.value.code != 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as bulk_denied:
        atk.main(["wi", "hold", "--all", "--yes", "--target-repo", "github.com/example/repo", "--force-lease", "理由"])
    assert bulk_denied.value.code != 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as hold_ok:
        atk.main(
            [
                "wi",
                "hold",
                wi,
                "--state",
                "processing",
                "--target-repo",
                "github.com/example/repo",
                "--user-instruction",
                "--force-lease",
                "別セッション停止確認済み",
            ]
        )
    captured = capsys.readouterr()
    assert hold_ok.value.code == 0, captured.err
    assert "自分が所有しないWIを拒否する検査（リース不一致）を--force-leaseにより飛ばした" in captured.err

    entry.write_text(entry.read_text(encoding="utf-8").replace("state: hold", "state: processing"), encoding="utf-8")
    git_repository.commit_all(notes, "back to processing")
    with pytest.raises(SystemExit) as adopt_ok:
        atk.main(
            [
                "wi",
                "adopt",
                wi,
                "--target-repo",
                "github.com/example/repo",
                "--skip-push",
                "--force-lease",
                "手動統合後の採用回復",
            ]
        )
    captured = capsys.readouterr()
    assert adopt_ok.value.code == 0, captured.err
    assert "自分が所有しないWIを拒否する検査（リース不一致）を--force-leaseにより飛ばした" in captured.err

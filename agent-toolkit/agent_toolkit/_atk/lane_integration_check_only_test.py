from __future__ import annotations

import json
import pathlib
import shutil
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
)
from agent_toolkit._testing.lane_support import _create, _invoke, assign_wis

_WI = "20261023-000000-001.md"


def _prepare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, state: str = "processing"
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state=state)
    return repo, record, pathlib.Path(record["worktree"])


def _commit(worktree: pathlib.Path, message: str) -> str:
    (worktree / "feature").write_text(message + "\n", encoding="utf-8")
    return git_repository.commit_all(worktree, message)


def _check(
    capsys: pytest.CaptureFixture[str], record: dict[str, Any], repo: pathlib.Path, head: str, *options: str
) -> tuple[int, dict[str, Any], str]:
    return _invoke(capsys, *_integration_args(record, repo, head, "--check-only", *options))


def _saved(repo: pathlib.Path, record: dict[str, Any]) -> tuple[str, str]:
    return git_repository.git_output(repo, "rev-parse", "HEAD"), pathlib.Path(record["record_path"]).read_text(encoding="utf-8")


def _skip_adoption(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """採否の操作を実行せず、渡したargvを記録する。  pyfltr: allow-comment"""
    run = lane_integration_steps.integration_command
    finalized: list[list[str]] = []

    def finalization(*args: Any, **kwargs: Any) -> None:
        if args[2].startswith("wis:"):
            finalized.append(args[3])
            return
        run(*args, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", finalization)
    return finalized


@pytest.mark.parametrize(
    ("trailer", "options", "expected"),
    [
        pytest.param(False, (), "付け忘れと見分けられない", id="missing-trailer"),
        pytest.param(False, ("--adopt", _WI), "付け忘れと見分けられない", id="missing-trailer-of-chosen"),
        pytest.param(True, ("--adopt", "20261023-000000-077.md"), "割当に無いWI", id="unassigned"),
        pytest.param(True, ("--adopt", f"{_WI}=0123456"), "commitを解決できない", id="unknown-commit"),
        pytest.param(
            True, ("--return", f"{_WI}=20261023-000000-077.md"), "待つWIのファイルが見つからない", id="unknown-upstream"
        ),
        pytest.param(True, ("--reject", _WI), "不採用には理由が要る", id="reject-without-reason"),
        pytest.param(True, ("--leave", _WI), "扱わないWIのcommitが統合の範囲にある", id="leave-with-commit"),
        pytest.param(
            True,
            ("--adopt", _WI, "--note", f"{_WI}={{{{integrated_head_short}}}}"),
            "置き換わっていない参照",
            id="unfilled-note",
        ),
    ],
)
def test_check_only_rejects_like_integrate_without_changing_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    trailer: bool,
    options: tuple[str, ...],
    expected: str,
) -> None:
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys)
    head = _commit(worktree, f"実装\n\nWI: {_WI}" if trailer else "対応付けの無い実装")
    before = _saved(repo, record)

    rc, _, stderr = _check(capsys, record, repo, head, *options)
    assert rc == 2 and expected in stderr, stderr
    assert _saved(repo, record) == before
    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, head, *options))
    assert rc == 2 and expected in stderr, stderr
    assert _saved(repo, record) == before


def test_check_only_shows_each_treatment_and_integrate_accepts_the_same_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys)
    (worktree / "pyproject.toml").write_text(
        '[tool.agent-toolkit.lane-integration]\nverification = ["python", "check.py"]\n', encoding="utf-8"
    )
    _commit(worktree, "対応付けの無い実装")
    rc, _, stderr = _invoke(capsys, "integrate", "--record", record["record_path"], "--check-only")
    assert rc == 2 and f"{_WI}: 手を付けていない" in stderr, stderr
    git_repository.git_output(worktree, "commit", "--amend", "-m", f"実装\n\nWI: {_WI}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    before = _saved(repo, record)

    rc, result, stderr = _invoke(capsys, "integrate", "--record", record["record_path"], "--check-only")

    line = f"{_WI}: 採用（`WI:`の行を持つcommit 1件、状態 processing）"
    assert rc == 0 and result["treatments"] == [line] and line in stderr, stderr
    assert result["passed"] and result["target_contained"]
    assert result["project_verification"] == [["python", "check.py", before[0]]]
    rc, _, stderr = _invoke(capsys, "integrate", "--record", record["record_path"])
    assert rc == 2 and "--reviewed-head" in stderr
    assert _saved(repo, record) == before

    finalized = _skip_adoption(monkeypatch)
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert rc == 0 and result["phase"] == "finalized", stderr
    assert len(finalized) == 1 and "adopt" in finalized[0] and _WI in finalized[0]
    note = pathlib.Path(finalized[0][finalized[0].index("--note-file") + 1]).read_text(encoding="utf-8")
    assert head[:7] in note


def test_check_only_reports_target_not_contained(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys, state="adopted")
    head = _commit(worktree, "実装")
    (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の前進")

    rc, result, stderr = _check(capsys, record, repo, head)

    assert rc == 0, stderr
    assert not result["target_contained"] and result["project_verification"] == []


@pytest.mark.parametrize(
    ("verification", "advanced", "warned"),
    [("", True, True), ("true", True, False), ("", False, False)],
    ids=["empty", "specified", "target-contained"],
)
def test_check_only_tells_the_rejection_that_only_run_verification_adds(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verification: str,
    advanced: bool,
    warned: bool,
) -> None:
    """単独の事前検査は合格のまま、`--run-verification`を付けた時だけ拒否される入力を知らせる。  pyfltr: allow-comment

    2026-12-22、事前検査を`--check-only`だけで通した担当が、本実行の`--run-verification`で拒否されてやり直した。
    """
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys, state="adopted")
    head = _commit(worktree, "実装")
    if advanced:
        (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
        git_repository.commit_all(repo, "統合先の前進")
    before = _saved(repo, record)
    expected = "統合先の取り込みの後に動かす検証がない"

    rc, result, stderr = _check(capsys, record, repo, head)
    assert rc == 0 and result["passed"], stderr
    assert ("run_verification_rejection" in result) == (advanced)
    rc, result, stderr = _check(capsys, record, repo, head, "--run-verification", *([verification] if verification else []))
    assert (rc == 2 and expected in stderr) if warned else (rc == 0 and result["passed"]), stderr
    assert _saved(repo, record) == before


def test_next_integration_after_finalized_rejects_missing_merge_verification_before_saving(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """最終化済みの統合の次の統合も、取り込みの後の検証がなければ、保存する前に拒否する。  pyfltr: allow-comment"""
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys, state="adopted")
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, _commit(worktree, "1回目の成果")))
    assert rc == 0 and result["phase"] == "finalized", stderr
    second = _commit(worktree, "2回目の成果")
    (repo / "other").write_text("統合先の前進\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の前進")
    before = _saved(repo, record)

    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, second, "--run-verification"))
    assert rc == 2 and "統合先の取り込みの後に動かす検証がない" in stderr, stderr
    assert _saved(repo, record) == before
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, second, "--run-verification", "true"))
    assert rc == 0 and result["phase"] == "finalized", stderr


_DEFERRED = "20261023-000000-002.md"
_OUTSIDE = "20261023-000000-003.md"


def _merge_group_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, outside: bool
) -> tuple[pathlib.Path, dict[str, Any], str]:
    """通常adoptと延期adoptの組を1レーンに置き、outsideでは組の1件をレーン外に残す。  pyfltr: allow-comment"""
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys)
    notes = tmp_path / "notes"
    assign_wis(record, _WI, _DEFERRED)
    original = wi_entry_files.entry_path(notes, _WI, state="processing").read_text(encoding="utf-8")
    grouped = original.replace("target_repo:", "merge_branch: handoff/group\ntarget_repo:", 1)
    for name in (_WI, _DEFERRED, *([_OUTSIDE] if outside else [])):
        wi_entry_files.entry_path(notes, name, state="processing").write_text(grouped, encoding="utf-8")
    head = _commit(worktree, f"実装\n\nWI: {_WI}\nWI: {_DEFERRED}")
    entry = wi_entry_files.entry_path(notes, _DEFERRED, state="processing")
    entry.write_text(wi_entry_files.with_observation(grouped, commit=head), encoding="utf-8")
    return repo, record, head


def test_mixed_deferred_and_adopted_merge_group_integrates_without_workaround(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, head = _merge_group_lane(tmp_path, monkeypatch, capsys, outside=False)
    before = _saved(repo, record)

    rc, result, stderr = _check(capsys, record, repo, head)

    assert rc == 0, stderr
    assert [line.split("（")[0] for line in result["treatments"]] == [f"{_WI}: 採用", f"{_DEFERRED}: 観測待ち"]
    assert _saved(repo, record) == before
    _skip_adoption(monkeypatch)
    rc, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert rc == 0 and result["phase"] == "finalized", stderr


def test_merge_group_member_outside_lane_is_rejected_by_check_only_and_integrate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, head = _merge_group_lane(tmp_path, monkeypatch, capsys, outside=True)
    before = _saved(repo, record)
    expected = f"同じmerge_branchの未終了のWIが不足（handoff/group: {_OUTSIDE}）"

    rc, _, stderr = _check(capsys, record, repo, head)

    assert rc == 2 and expected in stderr
    assert _saved(repo, record) == before
    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert rc == 2 and expected in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == before[0]


def test_adoption_without_merge_does_not_record_an_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys)
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    finalized = _skip_adoption(monkeypatch)

    rc, _, stderr = _invoke(capsys, *_integration_args(record, repo, head, "--no-merge", "--adopt", _WI))

    assert rc == 0, stderr
    note = pathlib.Path(finalized[0][finalized[0].index("--note-file") + 1]).read_text(encoding="utf-8")
    assert "統合先を変えずに" in note and head[:7] in note


@pytest.mark.parametrize("phase", ["prepared", "merging", "verified"])
def test_restart_keeps_the_chosen_treatment_of_the_interrupted_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    """旧い版が途中まで進めた統合の未完の指定も、指定し直さずに引き継ぐ。  pyfltr: allow-comment"""
    repo, record, worktree = _prepare(tmp_path, monkeypatch, capsys)
    reviewed = _commit(worktree, f"途中成果\n\nWI: {_WI}")
    row = {"name": _WI, "commands": [], "partial_continue": True}
    saved = {"reviewed_head": reviewed, "manifest": {"plans": [], "wis": [row], "processed_wis": []}}
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["integration"] = {"phase": phase, "input": saved, "input_digest": "", "old_head": reviewed}
    path.write_text(json.dumps(stored), encoding="utf-8")
    (worktree / "resolved").write_text("競合の解消\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "競合を解消する")

    rc, result, stderr = _check(capsys, record, repo, head, "--restart-review")

    assert rc == 0 and result["treatments"][0].startswith(f"{_WI}: 続ける（指定"), stderr


def test_integration_of_a_missing_worktree_names_the_command_that_rebuilds_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, record = _create(tmp_path, monkeypatch, capsys)
    head = git_repository.git_output(record["worktree"], "rev-parse", "HEAD")
    shutil.rmtree(record["worktree"])

    code, _, stderr = _invoke(capsys, "integrate", "--record", record["record_path"], "--reviewed-head", head, "--check-only")

    assert code == 2 and "作業ツリーが無い" in stderr and "atk lane create" in stderr, stderr

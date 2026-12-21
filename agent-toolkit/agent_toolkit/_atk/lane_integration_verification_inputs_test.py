from __future__ import annotations

import json
import pathlib
import sys
import time

import pytest

from agent_toolkit._atk import lane_integration_steps, run_command, verification_inputs
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke


@pytest.mark.parametrize(
    "change", ["same", "content", "added", "removed", "unknown", "uncaptured", "legacy", "mixed", "failed"]
)
def test_integration_reuses_only_identified_unchanged_ignored_tree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / ".gitignore").write_text("data/\n", encoding="utf-8")
    tree = worktree / "data" / ".pytest_cache"
    tree.mkdir(parents=True)
    (tree / "input.txt").write_text("before", encoding="utf-8")
    counter = tmp_path / "calls"
    checker = [
        sys.executable,
        "-c",
        "from pathlib import Path; import sys; "
        "tree = Path('data/.pytest_cache'); "
        "print([(p.name, p.read_text() if p.is_file() else None) for p in sorted(tree.iterdir())]); "
        "with_counter = Path(sys.argv[1]); "
        "with_counter.write_text((with_counter.read_text() if with_counter.exists() else '') + 'x'); "
        "raise SystemExit(sys.argv[2] == 'failed' and with_counter.read_text() == 'x')",
        str(counter),
        change,
    ]
    head = git_repository.commit_all(worktree, "入力を読む必須検証")
    clock = time.time_ns
    monkeypatch.setattr(verification_inputs.time, "time_ns", lambda: clock() + 2_000_000_000)
    with monkeypatch.context() as capture:
        if change == "uncaptured":
            capture.setattr(verification_inputs, "_SCAN_ENTRIES", 1)
        saved, code, failure = run_command.execute(checker, worktree, 30)
    assert code == (1 if change == "failed" else 0) and failure is None
    assert (saved["verification_inputs"] is None) == (change in {"uncaptured", "failed"})
    assert counter.read_text() == "x"

    assert saved["record_path"] is not None
    source = pathlib.Path(saved["record_path"])
    sources = [str(source)]
    if change == "content":
        (tree / "input.txt").write_text("after", encoding="utf-8")
    elif change == "added":
        (tree / "empty").mkdir()
    elif change == "removed":
        (tree / "input.txt").unlink()
        (tree / "empty").mkdir()
    elif change == "unknown":
        monkeypatch.setattr(verification_inputs, "_SCAN_ENTRIES", 1)
    elif change in {"legacy", "mixed"}:
        saved.pop("verification_inputs_version")
        legacy = tmp_path / "legacy.json"
        legacy.write_text(json.dumps(saved), encoding="utf-8")
        sources = [str(legacy), str(source)] if change == "mixed" else [str(legacy)]

    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "verification": [checker], "verification_records": sources}), encoding="utf-8")
    code, state, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--run-verification")
    assert code == 0 and state["phase"] == "finalized", stderr
    result = state["results"]["verification-0"]
    if change in {"same", "mixed"}:
        assert result["reused_from"] == str(source)
        assert counter.read_text() == "x"
        assert "必須検査を一度実行します" not in stderr
        if change == "mixed":
            assert "保存済み検証の入力の同定方式が異なる" in stderr
    else:
        assert "reused_from" not in result
        assert counter.read_text() == "xx"
        reason = {
            "unknown": "現在の検証入力を同定できない",
            "uncaptured": "保存済み検証の入力を同定できていない",
            "legacy": "保存済み検証の入力の同定方式が異なる",
            "failed": "child_exit_code",
        }.get(change, "検証入力が変わった")
        assert reason in stderr and "必須検査を一度実行します" in stderr
        if change == "content":
            assert "after" in pathlib.Path(result["stdout_path"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("external", ["same", "changed", "missing", "mutated-during-run"])
def test_resumed_integration_reuses_range_but_retries_project_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], external: str
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    target = git_repository.git_output(repo, "rev-parse", "HEAD")
    range_calls = tmp_path / "range-calls"
    project_calls = tmp_path / "project-calls"
    external_targets = tmp_path / "targets"
    if external != "missing":
        external_targets.write_text("before", encoding="utf-8")
    head = _commit_project_failing_once(worktree, project_calls)
    checker = [
        sys.executable,
        "-c",
        "from pathlib import Path; import sys; targets, counter = map(Path, sys.argv[1:3]); "
        "print(targets.read_text() if targets.exists() else '入力なし'); "
        "if_first = sys.argv[3] == 'mutated-during-run' and not counter.exists(); "
        "targets.write_text('after') if if_first else None; "
        "counter.write_text((counter.read_text() if counter.exists() else '') + 'x')",
        str(external_targets),
        str(range_calls),
        external,
    ]
    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(
        json.dumps({**data, "verification": [checker], "verification_input_files": [str(external_targets)]}),
        encoding="utf-8",
    )
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    clock = time.time_ns
    monkeypatch.setattr(verification_inputs.time, "time_ns", lambda: clock() + 2_000_000_000)
    code, state, stderr = _invoke(capsys, *args)
    assert code != 0 and state["failed_step"] == "verification-project-0", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target
    assert range_calls.read_text() == project_calls.read_text() == "x"
    saved = state["results"]["verification-0"]["record_path"]
    inputs = json.loads(pathlib.Path(saved).read_text(encoding="utf-8"))["verification_inputs"]
    if external in {"missing", "mutated-during-run"}:
        assert inputs is None
    else:
        assert str(external_targets) in inputs
    if external == "changed":
        external_targets.write_text("after", encoding="utf-8")
    code, resumed, stderr = _invoke(capsys, *args)
    assert code == 0 and resumed["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert project_calls.read_text() == "xx"
    result = resumed["results"]["verification-0"]
    if external == "same":
        assert result["reused_from"] == saved and range_calls.read_text() == "x"
    else:
        assert "reused_from" not in result and range_calls.read_text() == "xx"
        if external == "changed":
            assert "after" in pathlib.Path(result["stdout_path"]).read_text(encoding="utf-8")


def test_restart_review_reuses_previous_success_for_same_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    range_calls = tmp_path / "range-calls"
    project_calls = tmp_path / "project-calls"
    head = _commit_project_failing_once(worktree, project_calls)
    checker = [
        sys.executable,
        "-c",
        "from pathlib import Path; import sys; counter = Path(sys.argv[1]); "
        "counter.write_text((counter.read_text() if counter.exists() else '') + 'x')",
        str(range_calls),
    ]
    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "verification": [checker]}), encoding="utf-8")
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    clock = time.time_ns
    monkeypatch.setattr(verification_inputs.time, "time_ns", lambda: clock() + 2_000_000_000)
    code, state, stderr = _invoke(capsys, *args)
    assert code != 0 and state["failed_step"] == "verification-project-0", stderr
    saved = state["results"]["verification-0"]["record_path"]

    code, resumed, stderr = _invoke(capsys, *args, "--restart-review")
    assert code == 0 and resumed["phase"] == "finalized", stderr
    assert resumed["results"]["verification-0"]["reused_from"] == saved
    assert range_calls.read_text() == "x"
    assert project_calls.read_text() == "xx"


@pytest.mark.parametrize("fixed", [True, False])
def test_restart_review_hands_previous_failure_to_project_verification_of_fixed_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fixed: bool
) -> None:
    """失敗後に直した候補の再開では前回の実行記録を渡し、直していなければ統合先を進めない。  pyfltr: allow-comment"""
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    seen = tmp_path / "seen"
    project = [
        sys.executable,
        "-c",
        "from pathlib import Path; import os, sys; seen = Path(sys.argv[1]); "
        "seen.write_text((seen.read_text() if seen.exists() else '') "
        f"+ os.environ.get('{lane_integration_steps.PREVIOUS_RECORD_ENV}', '-') + '\\n'); "
        "raise SystemExit(0 if Path('fixed').exists() else 1)",
        str(seen),
    ]
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(project) + "\n", encoding="utf-8"
    )
    head = git_repository.commit_all(worktree, "合成候補の必須検証")
    manifest = _write_empty_finalization_manifest(tmp_path)
    code, failed, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--run-verification")
    assert code != 0 and failed["failed_step"] == "verification-project-0", stderr
    previous = failed["results"]["verification-project-0"]["record_path"]
    receipt = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]["results"]
    for result in (failed["results"], receipt):
        measured = result["verification-project-0"]
        assert measured["timing"]["started_at"] and measured["timing"]["elapsed"] > 0
        assert measured["argv_digest"].startswith("sha256-json-v1:")
    target = git_repository.git_output(repo, "rev-parse", "HEAD")
    (worktree / ("fixed" if fixed else "other")).write_text("", encoding="utf-8")
    repaired = git_repository.commit_all(worktree, "失敗の修正")

    args = (*_integration_args(record, repo, manifest, repaired), "--restart-review", "--run-verification")
    code, resumed, stderr = _invoke(capsys, *args)

    assert seen.read_text(encoding="utf-8").splitlines() == ["-", previous]
    result = resumed["results"]["verification-project-0"]
    assert result["narrowed_from"] == previous
    if fixed:
        assert code == 0 and resumed["phase"] == "finalized", stderr
        return
    assert code != 0 and resumed["failed_step"] == "verification-project-0", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target


def _commit_project_failing_once(worktree: pathlib.Path, calls: pathlib.Path) -> str:
    project = [
        sys.executable,
        "-c",
        "from pathlib import Path; import sys; counter = Path(sys.argv[1]); "
        "counter.write_text((counter.read_text() if counter.exists() else '') + 'x'); "
        "raise SystemExit(counter.read_text() == 'x')",
        str(calls),
    ]
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(project) + "\n", encoding="utf-8"
    )
    return git_repository.commit_all(worktree, "合成候補の必須検証")


@pytest.mark.parametrize(("name", "same"), [("UPDATE_DOTFILES_RUN_ID", True), ("PATH", False)])
def test_narrowing_compares_conditions_like_reuse(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str, same: bool
) -> None:
    """失敗後の試験の絞り込みも、起動ごとの値の違いだけでは条件を変えたと扱わない。  pyfltr: allow-comment"""
    monkeypatch.setenv(name, "first")
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"execution_conditions": run_command.execution_conditions()}), encoding="utf-8")
    monkeypatch.setenv(name, "second")
    assert lane_integration_steps._same_conditions(str(record), None) is same

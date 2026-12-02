from __future__ import annotations

import json
import pathlib
import sys
import time

import pytest

from agent_toolkit._atk import run_command, verification_inputs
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
    code, state, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
    assert code == 0 and state["phase"] == "finalized", stderr
    result = state["results"]["verification-0"]
    if change in {"same", "mixed"}:
        assert result["reused_from"] == str(source)
        assert counter.read_text() == "x"
        assert "統合時は必須検査を一度実行する" not in stderr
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
        assert reason in stderr and "統合時は必須検査を一度実行する" in stderr
        if change == "content":
            assert "after" in pathlib.Path(result["stdout_path"]).read_text(encoding="utf-8")

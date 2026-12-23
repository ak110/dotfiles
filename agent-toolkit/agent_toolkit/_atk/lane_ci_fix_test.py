from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps, lane_records
from agent_toolkit._common import delegated_session


def _record(worktree: pathlib.Path, lane: str = "lane-20261208-000000-001", **values: Any) -> pathlib.Path:
    path = lane_records.record_directory("/repo/.git", "develop") / f"{lane}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"lane": lane, "worktree": str(worktree), **values}), encoding="utf-8")
    return path


def _verification_environment(record: pathlib.Path, monkeypatch: pytest.MonkeyPatch, key: str) -> dict[str, str] | None:
    captured: list[dict[str, Any]] = []

    def execute(*_args: object, **kwargs: Any) -> tuple[dict[str, Any], int, None]:
        captured.append(kwargs)
        return {}, 0, None

    monkeypatch.setattr(lane_integration_steps.run_command, "execute", execute)
    monkeypatch.setattr(lane_integration_steps, "_range_input_files", lambda *_args: [])
    monkeypatch.setattr(lane_integration_steps._lane_records, "persist_observed", lambda _record, _key, observed: observed)  # noqa: SLF001
    state: dict[str, Any] = {"completed": [], "input": {"manifest": {}}}
    lane_integration_steps.integration_command(
        {**json.loads(record.read_text(encoding="utf-8")), "record_path": str(record)},
        state,
        key,
        ["true"],
        record.parent,
        timeout=None,
        shared_slot=False,
    )
    [kwargs] = captured
    return kwargs.get("extra_env")


def test_ci_fix_launch_marks_lane_and_integration_verification_requests_priority(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI修正担当を起動したレーンの統合時検証だけが印を受け取り、他のレーンと検証以外は受け取らない。  pyfltr: allow-comment"""
    worktree = tmp_path / "lane"
    worktree.mkdir()
    record = _record(worktree)

    assert _verification_environment(record, monkeypatch, "verification-0") is None
    assert lane_records.mark_ci_fix(tmp_path / "other") is None
    assert lane_records.mark_ci_fix(worktree) == record
    assert _verification_environment(record, monkeypatch, "verification-0") == {delegated_session.SLOT_PRIORITY_ENV: "1"}
    assert _verification_environment(record, monkeypatch, "wis:20261208-000000-001.md:0") is None


def test_ci_fix_mark_goes_to_the_lane_that_borrowed_the_slot(tmp_path: pathlib.Path) -> None:
    worktree = tmp_path / "lane"
    worktree.mkdir()
    suspended = _record(worktree, "lane-20261207-000000-001", recovery={"phase": "done"})
    current = _record(worktree)

    assert lane_records.mark_ci_fix(worktree) == current
    assert not lane_records.ci_fix_marker(suspended).exists()


def test_ci_fix_mark_is_removed_with_the_lane_record(tmp_path: pathlib.Path) -> None:
    """印は登録の回収で消え、登録の無い印は片付けで消える。  pyfltr: allow-comment"""
    worktree = tmp_path / "lane"
    worktree.mkdir()
    record = _record(worktree)
    lane_records.mark_ci_fix(worktree)
    with lane_records.lane_locked(record) as lock:
        lane_records.retire_record(record, lock)
    assert not lane_records.ci_fix_marker(record).exists()

    orphan = lane_records.ci_fix_marker(_record(worktree))
    lane_records.mark_ci_fix(worktree)
    orphan.with_suffix(".json").unlink()
    lane_records.sweep()
    assert not orphan.exists()

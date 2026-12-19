from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agent_toolkit._common import session_review, usage_forecast
from agent_toolkit._git import stale_lock
from agent_toolkit._plan import selection


def test_pending_preserves_optional_and_external_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_review, "directory", lambda: tmp_path)
    assert session_review.pending() == []
    path = tmp_path / "pending" / "sample.json"
    path.parent.mkdir()
    sid = "01a28ebb-7b2e-7fb3-9d0b-901ba61ff2fe"
    row = {"host": "codex", "session_id": sid, "key": f"codex-{sid}", "generation": "g", "extension": 1}
    session_review.write(path, row)
    assert session_review.pending() == [row]


def test_weekly_window_absence_and_sample_time() -> None:
    assert usage_forecast.codex_weekly_window({}, {}) is None
    raw = {"engine": "codex", "window_id": "weekly", "used_percent": 50, "resets_at": 604800}
    window = usage_forecast.codex_weekly_window({"windows": [raw]}, {})
    assert window is not None
    assert "duration_seconds" not in raw
    assert usage_forecast.forecast(window, now=151200).kind == "missing"
    assert usage_forecast.forecast({**window, "observed_at": 151200}, now=151200) == usage_forecast.LimitTime(
        "exhausted", at=302400
    )


def test_lane_integration_legacy_and_explicit_state() -> None:
    assert selection.compact_lane_candidate_count({"レーン順序": []}) is None
    assert selection.compact_lane_candidate_count({"レーン順序": [], "レーン上限の候補数": 0}) == 0
    assert selection.wi_is_integrated({"lane": "lane-01"}, {"lane-01"})
    assert not selection.wi_is_integrated({"レーン": "lane-01", "統合状態": "未統合"}, {"lane-01"})
    assert selection.correction_coefficients({"係数": 1.25}) == (1.25, 1.25)
    assert selection.correction_coefficients({"実装係数": 1.5, "統合係数": 1.25}) == (1.5, 1.25)


def test_unreadable_lock_owner_is_not_an_orphan(tmp_path: Path) -> None:
    lock = tmp_path / "index.lock"

    def empty() -> stale_lock.ProcessScan:
        return stale_lock.ProcessScan((), False)

    context = stale_lock.LockContext(lambda: False, empty, empty)
    assert stale_lock.assess(lock, context).verdict == "gone"
    lock.touch()
    orphan = stale_lock.assess(lock, context)
    assert orphan.verdict == "orphan" and orphan.reclaimable and not orphan.immediate
    (tmp_path / stale_lock.RECORD_NAME).write_text("{", encoding="utf-8")
    unreadable = stale_lock.assess(lock, context)
    assert unreadable.verdict == "owner-unknown" and not unreadable.reclaimable
    assert lock.exists()


def test_stored_window_matches_observation_fields() -> None:
    import dataclasses

    from agent_toolkit._common import usage_observation

    assert set(usage_observation.StoredWindow.__annotations__) == {
        field.name for field in dataclasses.fields(usage_observation.QuotaWindow)
    }


if TYPE_CHECKING:
    from agent_toolkit._common import claude_connection, session_cost, usage_observation

    # pyfltr: allow-comment — 各誤りの診断が消えると、ty の unused-ignore-comment が静的検査を失敗させる。
    stale_lock.Assessment("not-known", False)  # ty: ignore[invalid-argument-type]
    session_review.discard_pending({"host": "codex"})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]
    usage_observation.snapshot()["current_window_typo"]  # ty: ignore[invalid-typed-dict-key]
    selection.correction_coefficients({"係数": "wrong"})  # ty: ignore[invalid-argument-type]
    session_cost.CostRecord("r", "codex", [], "unknown")  # ty: ignore[invalid-argument-type]
    session_cost.CostEstimate().to_json()["known_dollars"]  # ty: ignore[invalid-typed-dict-key]
    claude_connection.Connection("unknown")  # ty: ignore[invalid-argument-type]

    from agent_toolkit._atk import config_usage, run_skill_batch_evidence
    from agent_toolkit._atk.loop import snapshot
    from agent_toolkit._atk.serve import wi_operations
    from agent_toolkit._atk.wi import operation_permissions
    from agent_toolkit._common import operation_approvals, session_review_storage

    def _reject_unknown_fields(
        summary: snapshot.Snapshot,
        result: wi_operations.BatchResult,
        interruption: run_skill_batch_evidence.Interruption,
        approval: operation_approvals.Approval,
        batch: session_review_storage.ActiveBatch,
    ) -> None:
        config_usage.ResolvedStage(stage="x", candidates="x")  # ty: ignore[missing-typed-dict-key]
        summary["misspelled"]  # ty: ignore[invalid-typed-dict-key]
        operation_permissions.permission_status("session")["missing_status"]  # ty: ignore[invalid-typed-dict-key]
        result["misspelled"]  # ty: ignore[invalid-typed-dict-key]
        interruption["misspelled"]  # ty: ignore[invalid-typed-dict-key]
        approval["state"] = "unknown-approval"  # ty: ignore[invalid-assignment]
        batch["failure_ky"]  # ty: ignore[invalid-typed-dict-key]
        batch["status"] = "unknown-batch"  # ty: ignore[invalid-assignment]


def test_review_snapshot_keeps_all_saved_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk import usage_control
    from agent_toolkit._common import usage_allocation

    monkeypatch.setattr(usage_control, "_pacing", lambda *, redact: [])
    snapshot = usage_allocation.Snapshot()
    assert usage_control._snapshot(snapshot) == {**snapshot.model_dump(mode="json"), "pacing": []}

    from agent_toolkit._atk import wait_ci_forge
    from agent_toolkit._atk.loop.snapshot import Snapshot
    from agent_toolkit._atk.serve import process_loop_status, usage_routes
    from agent_toolkit._atk.wi.operation_permissions import permission_status

    def _internal_records(snapshot: Snapshot, counts: process_loop_status.Throughput) -> None:
        snapshot["verdict_non_merge_3h"] = "unknown"  # ty: ignore[invalid-assignment]
        counts["verdict_regular"] = "unknown"  # ty: ignore[invalid-assignment]
        snapshot["next_release"] = {"repo": [{"title": "test"}]}  # ty: ignore[invalid-assignment, missing-typed-dict-key]
        wait_ci_forge._gh_job_list("repo", {}, 1)[0]["database"]  # ty: ignore[invalid-typed-dict-key]
        wait_ci_forge._glab_job_list("repo", {}, 1)[0]["allowed"]  # ty: ignore[invalid-typed-dict-key]
        _pending: usage_routes._RemoteUsage = {"pending": True, "usage": {}}  # ty: ignore[invalid-assignment]
        permission_status("s", request_id="r")["approvals"][0]["requests"]  # ty: ignore[invalid-typed-dict-key]

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agent_toolkit._atk.loop import throughput
from agent_toolkit._common import session_review, usage_forecast
from agent_toolkit._git import stale_lock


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
    individual = {**raw, "scope": "model", "observed_at": 123}
    assert usage_forecast.codex_weekly_window({"windows": [individual]}, {}) is None
    window = usage_forecast.codex_weekly_window({"windows": [raw, individual]}, {})
    assert window is not None
    assert "duration_seconds" not in raw
    assert usage_forecast.forecast(window, now=151200).kind == "missing"
    assert usage_forecast.forecast({**window, "observed_at": 151200}, now=151200) == usage_forecast.LimitTime(
        "exhausted", at=302400
    )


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

    window = usage_observation.QuotaWindow("claude", "account", "five_hour", 10.0, 2.0, 1.0)
    assert usage_observation.stored_window(window) == dataclasses.asdict(window)


if TYPE_CHECKING:
    from agent_toolkit._common import claude_connection, session_cost, usage_observation

    stale_lock.Assessment("not-known", False)  # ty: ignore[invalid-argument-type]
    session_review.discard_pending({"host": "codex"})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]
    usage_observation.snapshot()["current_window_typo"]  # ty: ignore[invalid-typed-dict-key]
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
    from agent_toolkit._atk.serve import usage_routes
    from agent_toolkit._atk.wi.operation_permissions import permission_status

    def _internal_records(snapshot: Snapshot, history: throughput.History) -> None:
        snapshot["neglect"] = {"neglected": []}  # ty: ignore[missing-typed-dict-key]
        _kind = history.kind  # ty: ignore[missing-attribute]
        snapshot["next_release"] = {"repo": [{"title": "test"}]}  # ty: ignore[invalid-assignment, missing-typed-dict-key]
        wait_ci_forge.gh_job_list("repo", {}, 1)[0]["database"]  # ty: ignore[invalid-typed-dict-key]
        wait_ci_forge.glab_job_list("repo", {}, 1)[0]["allowed"]  # ty: ignore[invalid-typed-dict-key]
        _pending: usage_routes._RemoteUsage = {"pending": True, "usage": {}}  # ty: ignore[invalid-assignment]
        permission_status("s", request_id="r")["approvals"][0]["requests"]  # ty: ignore[invalid-typed-dict-key]

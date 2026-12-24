from __future__ import annotations

import datetime
import json
import pathlib
from typing import TYPE_CHECKING

import pytest

from agent_toolkit._agents_server import (
    shared_layout,
    state,
    status_descendants,
)

pytestmark = pytest.mark.usefixtures("_forbid_backend_process")


def _write_status_owner(
    state_root: pathlib.Path,
    root: str,
    *,
    heartbeat: datetime.datetime,
    session_id: str = "recovery-target",
) -> None:
    directory = shared_layout.status_directory(root, state_root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "root.json").write_text(
        json.dumps(
            {
                "version": 1,
                "host_session_id": None,
                "heartbeat_at": heartbeat.isoformat(),
                "sessions": [{"session_id": session_id, "status": "running"}],
            }
        ),
        encoding="utf-8",
    )


def test_live_writer_at_recorded_root_avoids_listing_other_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _write_status_owner(tmp_path, "z-recorded", heartbeat=datetime.datetime.now(datetime.UTC))
    _write_status_owner(tmp_path, "a-other", heartbeat=datetime.datetime.now(datetime.UTC), session_id="other")

    def unexpected_listing(*_args: object) -> list[str]:
        pytest.fail("有効な書込主体を確認した後に全rootを列挙した")

    monkeypatch.setattr(status_descendants, "list_root_session_ids", unexpected_listing)
    assert status_descendants.live_writer_holds_session("recovery-target", tmp_path, recorded_root="z-recorded")


@pytest.mark.parametrize("recorded_root", [None, "missing", "stale", "../other", "sessions"])
def test_missed_recorded_root_still_finds_a_different_live_writer(tmp_path: pathlib.Path, recorded_root: str | None) -> None:
    now = datetime.datetime.now(datetime.UTC)
    _write_status_owner(tmp_path, "stale", heartbeat=now - datetime.timedelta(days=1))
    _write_status_owner(tmp_path, "transferred", heartbeat=now)
    assert status_descendants.live_writer_holds_session("recovery-target", tmp_path, recorded_root=recorded_root)


@pytest.mark.parametrize("recorded_root", ["stale", "sessions", "../other"])
def test_expired_or_reserved_root_cannot_supply_a_positive_lookup(tmp_path: pathlib.Path, recorded_root: str) -> None:
    now = datetime.datetime.now(datetime.UTC)
    _write_status_owner(tmp_path, "stale", heartbeat=now - datetime.timedelta(days=1))
    _write_status_owner(tmp_path, "sessions", heartbeat=now)
    _write_status_owner(tmp_path, "../other", heartbeat=now)
    assert not status_descendants.live_writer_holds_session("recovery-target", tmp_path, recorded_root=recorded_root)


def test_recorded_root_is_rechecked_after_a_miss(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    list_roots = status_descendants.list_root_session_ids
    now = datetime.datetime.now(datetime.UTC)
    _write_status_owner(tmp_path, "original", heartbeat=now, session_id="other")

    def publish_before_full_listing(state_root: pathlib.Path | None) -> list[str]:
        _write_status_owner(tmp_path, "original", heartbeat=now)
        return list_roots(state_root)

    monkeypatch.setattr(status_descendants, "list_root_session_ids", publish_before_full_listing)
    assert status_descendants.live_writer_holds_session("recovery-target", tmp_path, recorded_root="original")


if TYPE_CHECKING:
    from agent_toolkit._agents_server import responses, state_resume

    def _stored_result_contract(session: state.SessionState) -> None:
        state_resume.terminal_result_payload(session)["status"] = "failed"
        state_resume.terminal_result_payload(session)["status"] = "unrecognized"  # ty: ignore[invalid-assignment]
        responses.excluded_candidate_payload({}).append({"engine": "codex"})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]

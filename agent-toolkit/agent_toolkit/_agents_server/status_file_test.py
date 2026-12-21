"""status_fileの基本動作の契約を検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import datetime
import json
import logging
import os
import pathlib
from typing import TYPE_CHECKING

import pytest

from agent_toolkit._agents_server import (
    retained_results,
    session_listing,
    shared_layout,
    shared_roots,
    state,
    status_descendants,
)
from agent_toolkit._agents_server import status_file as subject

pytestmark = pytest.mark.usefixtures("_forbid_backend_process")


@pytest.mark.asyncio
async def test_writer_logs_result_write_and_delete_without_body(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = state.SessionState("session-1", str(tmp_path))
    session.status = "completed"
    session.agent_message = "秘密の結果本文"
    session.record_turn_completed()
    session.touch()
    writer = subject.StatusFileWriter(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )

    with caplog.at_level(logging.INFO, logger="agent-toolkit.agents-server.status-file"):
        writer.retain_result(session)
        writer.delete_result(session.session_id, collector="mcp-wait")

    assert "result_written session_id=session-1 writer=root.json" in caplog.text
    assert "result_deleted session_id=session-1 writer=root.json collector=mcp-wait" in caplog.text
    assert "秘密の結果本文" not in caplog.text


@pytest.mark.asyncio
async def test_status_file_includes_updated_at(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("session-1", str(tmp_path))
    session.announced = True
    writer = subject.StatusFileWriter(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )

    writer.activate()
    saved = json.loads(writer.path.read_text(encoding="utf-8"))

    assert saved["sessions"][0]["updated_at"] == session.updated_at
    writer.deactivate()


@pytest.mark.parametrize("reason", ["preferred", "usage_limit", "unavailable", "unknown"])
@pytest.mark.asyncio
async def test_saved_launch_reason_is_kept_but_not_listed(tmp_path, reason):
    session = state.SessionState("session-1", str(tmp_path))
    session.announced = True
    if reason != "unknown":
        session.launch_preference = {"reason": reason, "detail": "詳細でだけ読む"}
    writer = subject.StatusFileWriter(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    try:
        writer.activate()
        [saved] = json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
        assert saved.get("launch_preference", {}).get("reason", "unknown") == reason
        name = session_listing.session_name(saved)
        assert "[" not in name and "詳細でだけ読む" not in name
    finally:
        writer.deactivate()


@pytest.mark.asyncio
async def test_inner_writer_projects_parent_thread_id_into_host_session_id(tmp_path: pathlib.Path) -> None:
    identity = shared_roots.resolve_status_file_identity(
        {"AGENT_TOOLKIT_OWNER_SESSION": "root", "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer"}
    )
    assert identity is not None
    sessions = {
        launch_kind: state.SessionState(
            f"{launch_kind}-session",
            str(tmp_path),
            launch_kind=launch_kind,
            announced=True,
        )
        for launch_kind in ("delegate", "explore", "shell")
    }
    writer = subject.StatusFileWriter(sessions, identity, state_root=tmp_path, aggregate_seconds=0)
    writer.activate()
    assert json.loads(writer.path.read_text(encoding="utf-8"))["host_session_id"] == "writer"

    shared_roots.write_host_alias("root", "writer", "parent-thread", tmp_path)
    writer.flush()

    payload = json.loads(writer.path.read_text(encoding="utf-8"))
    assert payload["host_session_id"] == "parent-thread"
    assert len(payload["sessions"]) == 3
    assert writer.path in shared_layout.list_status_files("root", tmp_path)
    writer.deactivate()


@pytest.mark.asyncio
async def test_api_error_record_reaches_status_file_without_activity(tmp_path: pathlib.Path) -> None:
    """API失敗の診断は活動時刻を変えず、CLIが読む状態ファイルへ届く。"""
    session = state.SessionState("claude-session", str(tmp_path), engine="claude", announced=True)
    session.updated_at = "2000-01-01T00:00:00+00:00"
    writer = subject.StatusFileWriter(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root", "root.json", None),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    writer.activate()

    session.record_api_error("rate_limit_error", 429)
    writer.flush()

    payload = json.loads(writer.path.read_text(encoding="utf-8"))
    recorded = payload["sessions"][0]
    assert recorded["updated_at"] == "2000-01-01T00:00:00+00:00"
    assert recorded["api_error"]["type"] == "rate_limit_error"
    assert recorded["api_error"]["http_status"] == 429
    assert recorded["api_error"]["count"] == 1
    writer.deactivate()


@pytest.mark.asyncio
async def test_hosts_entries_are_removed_after_retention(tmp_path: pathlib.Path) -> None:
    """保持期限を過ぎた書込主体索引をactivate時に回収する。"""
    host_path = shared_layout.hosts_directory("root", tmp_path) / "writer.json"
    host_path.parent.mkdir(parents=True)
    host_path.write_text('{"version": 1, "host_session_id": "thread"}', encoding="utf-8")
    stale_at = datetime.datetime.now(datetime.UTC).timestamp() - state.RESULT_RETENTION_SECONDS - 1
    os.utime(host_path, (stale_at, stale_at))
    writer = subject.StatusFileWriter(
        {}, shared_roots.StatusFileIdentity("root", "root.json", None), state_root=tmp_path, aggregate_seconds=0
    )

    writer.activate()

    assert not host_path.exists()
    assert not host_path.parent.exists()
    writer.deactivate()


@pytest.mark.asyncio
async def test_host_alias_outlives_uncollected_nested_result(tmp_path: pathlib.Path) -> None:
    shared_roots.write_host_alias("root", "writer", "thread", tmp_path)
    host_path = shared_layout.hosts_directory("root", tmp_path) / "writer.json"
    stale_at = datetime.datetime.now(datetime.UTC).timestamp() - state.RESULT_RETENTION_SECONDS - 1
    os.utime(host_path, (stale_at, stale_at))
    results = shared_layout.results_directory("root", tmp_path)
    results.mkdir(exist_ok=True)
    result_path = results / "nested.json"
    result_path.write_text(
        json.dumps({"status": "completed", "agent_message": "完了", "turn_seq": 3, "owner_status_file": "writer.json"}),
        encoding="utf-8",
    )
    other = subject.StatusFileWriter(
        {}, shared_roots.StatusFileIdentity("root", "other.json", "other"), state_root=tmp_path, aggregate_seconds=0
    )

    other.activate()

    assert host_path.exists()
    assert shared_roots.resolve_wait_identity(
        {"AGENT_TOOLKIT_OWNER_SESSION": "root", "CODEX_THREAD_ID": "thread"}, None, tmp_path
    ) == shared_roots.StatusFileIdentity("root", "writer.json", "writer")
    assert retained_results.take_result("root", "nested", "writer.json", collector="test", state_root=tmp_path)[0] == {
        "status": "completed",
        "agent_message": "完了",
    }
    other.deactivate()
    assert not host_path.exists()


@pytest.mark.asyncio
async def test_writer_serializes_announced_sessions_and_removes_delivered(
    tmp_path: pathlib.Path,
) -> None:
    sessions: dict[str, state.SessionState] = {}
    writer = subject.StatusFileWriter(
        sessions,
        shared_roots.StatusFileIdentity("root", "root.json", None),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    writer.activate()
    hidden = state.SessionState("hidden", str(tmp_path), announced=False)
    visible = state.SessionState(
        "visible",
        str(tmp_path),
        engine="claude",
        model="sonnet[1m]",
        effort="low",
        model_type="execute",
        launch_kind="delegate",
        label="実装",
        announced=True,
    )
    sessions.update(hidden=hidden, visible=visible)
    visible.set_progress("進捗")
    writer.flush()

    payload = json.loads(writer.path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["host_session_id"] is None
    datetime.datetime.fromisoformat(payload["heartbeat_at"])
    assert [item["session_id"] for item in payload["sessions"]] == ["visible"]
    assert payload["sessions"][0]["progress"] == "進捗"
    datetime.datetime.fromisoformat(payload["sessions"][0]["started_at"])

    visible.status = "completed"
    visible.agent_message = "完了"
    visible.record_turn_completed()
    visible.touch()
    writer.flush()
    result_path = shared_layout.results_directory("root", tmp_path) / "visible.json"
    assert result_path.exists()
    result_path.unlink()
    writer.flush()
    assert not json.loads(writer.path.read_text(encoding="utf-8"))["sessions"]
    assert visible.result_delivered is True
    assert not result_path.exists()
    writer.deactivate()
    assert not writer.path.exists()
    assert not result_path.exists()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_terminal_error_saved_redacted_without_changing_live_result(tmp_path: pathlib.Path, asynchronous: bool) -> None:
    """同期・非同期の結果保存でエラーだけを伏せ、会話本文と判定コードを保つ。"""
    error = {
        "message": "password=fake-terminal",
        "stderr": "api_key=fake-stderr",
        "detail": [{"api_key": "fake-bare-terminal", "max_tokens": 123}],
        "code": 429,
    }
    session = state.SessionState("session-redaction", str(tmp_path), error=error, status="failed")
    session.agent_message = "会話 password=fake-conversation"
    session.record_turn_completed()
    session.touch()
    writer = subject.StatusFileWriter(
        {session.session_id: session},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    if asynchronous:
        await writer.retain_result_async(session)
    else:
        writer.retain_result(session)
    saved = writer.read_result(session.session_id)
    assert saved is not None
    assert "fake-terminal" not in str(saved["error"]) and "fake-stderr" not in str(saved["error"])
    assert isinstance(saved["error"], dict)
    assert saved["error"]["code"] == 429
    assert "fake-bare-terminal" not in str(saved["error"])
    assert saved["error"]["detail"][0]["max_tokens"] == 123
    assert saved["agent_message"] == session.agent_message
    assert session.error == error
    assert "fake-terminal" not in (session.terminal_error or "")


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


def test_projection_skips_rewriting_unchanged_content_until_heartbeat_is_due(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = subject.StatusFileWriter({}, shared_roots.StatusFileIdentity("root", "root.json", None), state_root=tmp_path)
    path = writer.path
    path.parent.mkdir(parents=True)
    clock = [1000.0]
    monkeypatch.setattr(subject.time, "monotonic", lambda: clock[0])
    writes: list[str] = []
    atomic_write = subject.atomic_write

    def record(target, content, **kwargs):
        writes.append(content)
        atomic_write(target, content, **kwargs)

    monkeypatch.setattr(subject, "atomic_write", record)

    def payload(heartbeat: str, rows: list[dict]) -> dict:
        return {"version": 1, "heartbeat_at": heartbeat, "updated_at": None, "sessions": rows}

    writer._write_projection(payload("h1", []))
    clock[0] += 1
    writer._write_projection(payload("h2", []))
    assert len(writes) == 1
    clock[0] += 1
    writer._write_projection(payload("h3", [{"session_id": "a"}]))
    assert len(writes) == 2
    assert json.loads(path.read_text(encoding="utf-8"))["sessions"] == [{"session_id": "a"}]
    clock[0] += subject.HEARTBEAT_INTERVAL_SECONDS
    writer._write_projection(payload("h4", [{"session_id": "a"}]))
    assert len(writes) == 3
    assert json.loads(path.read_text(encoding="utf-8"))["heartbeat_at"] == "h4"
    path.unlink()
    writer._write_projection(payload("h5", [{"session_id": "a"}]))
    assert len(writes) == 4
    assert path.is_file()


if TYPE_CHECKING:
    from agent_toolkit._agents_server import responses, state_resume

    def _stored_result_contract(session: state.SessionState) -> None:
        state_resume.terminal_result_payload(session)["status"] = "failed"
        state_resume.terminal_result_payload(session)["status"] = "unrecognized"  # ty: ignore[invalid-assignment]
        responses.excluded_candidate_payload({}).append({"engine": "codex"})  # ty: ignore[invalid-argument-type, missing-typed-dict-key]

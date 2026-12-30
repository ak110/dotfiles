from __future__ import annotations

import json
import pathlib
import sqlite3

import pytest

from agent_toolkit._agents_server import (
    delegation_ownership,
    notice_inbox,
    notify,
    shared_layout,
    shared_roots,
)
from agent_toolkit._testing import agents_wait_support, legacy_registry


def test_take_notices_keeps_invalid_values_and_removes_ordered_valid_notices(tmp_path: pathlib.Path) -> None:
    directory = shared_layout.notices_directory("root", tmp_path)
    directory.mkdir(parents=True)
    payloads = {
        "invalid-version.json": {"version": 2, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": "本文"},
        "invalid-session.json": {"version": 1, "session_id": "other", "sent_at": "2026-09-07T01:00:00Z", "body": "本文"},
        "invalid-sent-at.json": {"version": 1, "session_id": "target", "sent_at": 1, "body": "本文"},
        "invalid-body.json": {"version": 1, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": ["本文"]},
        "valid-late.json": {"version": 1, "session_id": "target", "sent_at": "2026-09-07T02:00:00Z", "body": "後"},
        "valid-same-b.json": {"version": 1, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": "同時刻B"},
        "valid-same-a.json": {"version": 1, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": "同時刻A"},
    }
    for name, payload in payloads.items():
        (directory / name).write_text(json.dumps(payload), encoding="utf-8")
    legacy_registry.publish(
        "target", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="parent", state_root=tmp_path
    )

    notices = agents_wait_support.take_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="parent.json"
    )

    assert notices == [
        {"body": "同時刻A"},
        {"body": "同時刻B"},
        {"body": "後"},
    ]
    assert {path.name for path in directory.iterdir()} == {
        "invalid-version.json",
        "invalid-session.json",
        "invalid-sent-at.json",
        "invalid-body.json",
    }


def test_waiting_later_delivers_saved_notice_once_to_its_recipient(tmp_path: pathlib.Path) -> None:
    identity = shared_roots.StatusFileIdentity("root", "child.json", "child")
    legacy_registry.publish(
        "child", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="parent", state_root=tmp_path
    )
    notify.save_notification("後から読む内容", identity, state_root=tmp_path)
    directory = shared_layout.notices_directory("root", tmp_path)
    saved = tuple(directory.iterdir())
    assert len(saved) == 1
    original = saved[0].read_bytes()

    assert not agents_wait_support.take_notices(
        "root", "child", tmp_path, recipient_session_id="other", owner_status_file="other.json"
    )
    assert tuple(directory.iterdir()) == saved
    assert saved[0].read_bytes() == original

    delivered = agents_wait_support.take_notices(
        "root", "child", tmp_path, recipient_session_id="parent", owner_status_file="parent.json"
    )
    assert delivered == [{"body": json.loads(original)["body"]}]
    assert not list(directory.iterdir())
    assert not agents_wait_support.take_notices(
        "root", "child", tmp_path, recipient_session_id="parent", owner_status_file="parent.json"
    )


def test_wait_round_without_notices_reads_no_status_files(tmp_path: pathlib.Path, monkeypatch) -> None:
    status = tmp_path / "agents-server" / "root"
    status.mkdir(parents=True)
    for writer in range(20):
        (status / f"writer-{writer}.json").write_text(json.dumps({"version": 1, "sessions": []}), encoding="utf-8")
    legacy_registry.publish(
        "target", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="parent", state_root=tmp_path
    )
    loaded: list[str] = []
    load_root = notice_inbox.status_reader.load_root

    def counting_load_root(root_session_id, *args, **kwargs):
        loaded.append(root_session_id)
        return load_root(root_session_id, *args, **kwargs)

    monkeypatch.setattr(notice_inbox.status_reader, "load_root", counting_load_root)

    def take() -> list[dict[str, str]]:
        return agents_wait_support.take_notices(
            "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="parent.json"
        )

    assert [take() for _round in range(3)] == [[], [], []]
    assert not loaded

    directory = shared_layout.notices_directory("root", tmp_path)
    directory.mkdir(parents=True, exist_ok=True)
    notice = {"version": 1, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": "届いた"}
    (directory / "target.20260907T010000000000.0123456789abcdef.json").write_text(json.dumps(notice), encoding="utf-8")
    assert take() == [{"body": "届いた"}]
    assert loaded == ["root"]


def test_reading_notices_is_repeatable_and_only_the_winner_delivers(tmp_path: pathlib.Path) -> None:
    directory = shared_layout.notices_directory("root", tmp_path)
    directory.mkdir(parents=True)
    legacy_registry.publish(
        "target", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="parent", state_root=tmp_path
    )
    damaged = directory / "target.bad.json"
    damaged.write_bytes(b"{")
    pending = notice_inbox.read_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="root.json"
    )
    assert pending == notice_inbox.read_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="root.json"
    )
    assert damaged.read_bytes() == b"{"
    taken = agents_wait_support.take_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="root.json"
    )
    assert len(taken) == 1 and "破損" in taken[0]["body"] and "削除しました" in taken[0]["body"]
    assert not notice_inbox.consume_notices(pending)
    assert not agents_wait_support.take_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="root.json"
    )


@pytest.mark.parametrize("operation", ["read_text", "unlink"])
def test_notice_access_error_preserves_original_and_reports_retry(
    operation: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    directory = shared_layout.notices_directory("root", tmp_path)
    directory.mkdir(parents=True)
    legacy_registry.publish(
        "target", state=legacy_registry.PublicationState.PENDING_RUNNING, launcher_session_id="parent", state_root=tmp_path
    )
    original = directory / "target.pending.json"
    original.write_text(
        json.dumps({"version": 1, "session_id": "target", "sent_at": "2026-09-07T01:00:00Z", "body": "本文"}),
        encoding="utf-8",
    )
    method = getattr(pathlib.Path, operation)

    def denied(path: pathlib.Path, *args, **kwargs):
        if path == original:
            raise PermissionError("通知だけアクセス不可")
        return method(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, operation, denied)
    assert not agents_wait_support.take_notices(
        "root", "target", tmp_path, recipient_session_id="parent", owner_status_file="root.json"
    )
    assert original.is_file()
    assert "ファイルを残した" in caplog.text and "送信元に再送" in caplog.text
    assert str(original) in caplog.text


def test_pending_names_uses_one_ownership_connection_for_all_senders(tmp_path, monkeypatch):
    directory = shared_layout.notices_directory("root", tmp_path)
    directory.mkdir(parents=True)
    for sender in ("first", "second", "other"):
        (directory / f"{sender}.1.json").touch()
        assert delegation_ownership.move(
            sender,
            previous="original",
            successor="next" if sender != "other" else "elsewhere",
            source=("root", "writer.json"),
            root=tmp_path,
        )
    connect = sqlite3.connect
    opened = []

    def track(database, *args, **kwargs):
        if "delegation-owners.sqlite3" in str(database):
            opened.append(database)
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", track)
    assert set(notice_inbox.pending_names("root", "writer.json", "next", tmp_path)) == {"first", "second"}
    assert len(opened) == 1

# テストでは状態ディレクトリ解決の内部境界を差し替える。

import datetime
import json
import pathlib

import pytest

from agent_toolkit._common import session_registry as subject
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.agents_server_support import (
    exited_process_identity,
)


@pytest.mark.parametrize("terminal", [False, True])
def test_version_one_record_is_unreadable(tmp_path: pathlib.Path, terminal: bool) -> None:
    legacy_registry.publish("old-session", state=legacy_registry.PublicationState.PENDING_RUNNING, state_root=tmp_path)
    path = subject.registry_directory(tmp_path) / "old-session.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(version=1, terminal=terminal)
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert subject.resolve("old-session", state_root=tmp_path).state is subject.Resolution.UNREADABLE


def test_publish_and_observe_terminal_state(tmp_path: pathlib.Path) -> None:
    legacy_registry.publish(
        "child-session", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path
    )
    path = subject.registry_directory(tmp_path) / "child-session.json"
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["version"] == 2
    assert payload["session_id"] == "child-session"
    assert payload["terminal"] is False
    assert payload["cwd"] == str(tmp_path.resolve())
    datetime.datetime.fromisoformat(payload["updated_at"])
    assert subject.resolve("child-session", state_root=tmp_path).state is subject.Resolution.RUNNING

    legacy_registry.publish("child-session", state=legacy_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    assert subject.resolve("child-session", state_root=tmp_path).state is subject.Resolution.TERMINAL


def test_resume_info_carries_launch_info_and_activity_times_and_accepts_legacy_record(tmp_path: pathlib.Path) -> None:
    launch_info = subject.LaunchInfo(label="lane-05-exec", prompt="依頼本文", created_at="2026-09-25T21:58:13+00:00")
    legacy_registry.publish(
        "created",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        launch_info=launch_info,
        started_at="2026-09-27T14:38:32+00:00",
        session_updated_at="2026-09-27T14:39:16+00:00",
        state_root=tmp_path,
    )
    legacy_registry.publish(
        "legacy", state=legacy_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path), state_root=tmp_path
    )

    created = subject.resolve("created", state_root=tmp_path).resume_info
    legacy = subject.resolve("legacy", state_root=tmp_path).resume_info

    assert created is not None
    assert created.launch_info == launch_info
    assert created.started_at == "2026-09-27T14:38:32+00:00"
    assert created.session_updated_at == "2026-09-27T14:39:16+00:00"
    payload = json.loads((subject.registry_directory(tmp_path) / "created.json").read_text(encoding="utf-8"))
    assert payload["version"] == 2
    assert payload["updated_at"] != created.session_updated_at
    assert legacy is not None
    assert legacy.launch_info == subject.LaunchInfo(label="", prompt="", created_at=None)
    assert legacy.started_at is None
    assert legacy.session_updated_at is None


@pytest.mark.parametrize(
    ("record", "changed", "closed"),
    [("completed", None, True), ("owner-gone", None, True), ("completed", "server", False), ("completed", "turn", False)],
)
def test_close_orphaned_releases_only_the_observed_owner_and_turn(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record: str, changed: str | None, closed: bool
) -> None:
    legacy_registry.own_as(monkeypatch, "old")
    legacy_registry.publish(
        "child",
        state=legacy_registry.PublicationState.PENDING_RUNNING
        if record == "owner-gone"
        else legacy_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        turn_seq=1,
        launch_info=subject.LaunchInfo(prompt="保存する依頼"),
        processes=(exited_process_identity(),),
        state_root=tmp_path,
    )
    path = subject.registry_directory(tmp_path) / "child.json"
    before = path.read_bytes()
    expected = ("other" if changed == "server" else "old", 2 if changed == "turn" else 1)

    assert subject.close_orphaned("child", expected_owner=expected, state_root=tmp_path) is closed

    resolution = subject.resolve("child", state_root=tmp_path)
    if not closed:
        assert path.read_bytes() == before
        return
    assert (resolution.state, resolution.released_reason) == (subject.Resolution.RELEASED, "retention_expired")
    assert resolution.resume_info is not None and resolution.resume_info.launch_info.prompt == "保存する依頼"
    assert resolution.resume_info.status == ("interrupted" if record == "owner-gone" else "completed")
    assert [turn.reason for turn in resolution.interrupted_turns] == (
        [subject.OWNER_PROCESSES_EXITED] if record == "owner-gone" else []
    )


def test_close_orphaned_keeps_a_record_reserved_for_resume(tmp_path: pathlib.Path) -> None:
    legacy_registry.publish(
        "child",
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        turn_seq=1,
        processes=(exited_process_identity(),),
        state_root=tmp_path,
    )
    legacy_registry.reserve_resume("child", 1, state_root=tmp_path)
    pending = subject.resolve("child", state_root=tmp_path)
    assert pending.phase is subject.Phase.RESUMING
    assert pending.resume_info is not None and pending.resume_info.turn_seq == 2
    assert not subject.close_orphaned("child", expected_owner=(None, 1), state_root=tmp_path)
    assert subject.resolve("child", state_root=tmp_path).phase is subject.Phase.RESUMING


def test_publish_and_observe_starting_state(tmp_path: pathlib.Path) -> None:
    legacy_registry.publish(
        "child-session", state=legacy_registry.PublicationState.PENDING_STARTING, cwd=str(tmp_path), state_root=tmp_path
    )

    resolution = subject.resolve("child-session", state_root=tmp_path)

    assert resolution.state is subject.Resolution.RUNNING
    assert resolution.resume_info is not None
    assert resolution.resume_info.status == "starting"


@pytest.mark.parametrize("reason", ["retention_expired", "stopped"])
def test_release_replaces_record_with_released_state(tmp_path: pathlib.Path, reason: subject.ReleaseReason) -> None:
    legacy_registry.publish("child-session", state=legacy_registry.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    legacy_registry.release("child-session", reason=reason, state_root=tmp_path)

    resolution = subject.resolve("child-session", state_root=tmp_path)
    assert resolution.state is subject.Resolution.RELEASED
    assert resolution.released_reason == reason
    assert resolution.released_at is not None
    assert datetime.datetime.fromisoformat(resolution.released_at).tzinfo is not None
    assert resolution.resume_info is not None
    assert subject.resolve("never-registered", state_root=tmp_path).state is subject.Resolution.MISSING


@pytest.mark.parametrize("session_id", ["", "../child", "child/session"])
def test_registry_rejects_invalid_session_id(session_id: str, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="invalid session_id"):
        subject.resolve(session_id, state_root=tmp_path)


def test_running_record_whose_recorded_processes_exited_resolves_as_interrupted(tmp_path: pathlib.Path) -> None:
    owner = subject.owner_process()
    assert owner is not None
    reused_pid = subject.ProcessIdentity(owner.pid, owner.create_time - 1.0, "other-generation")
    legacy_registry.publish(
        "orphaned",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        processes=(exited_process_identity(), reused_pid),
        state_root=tmp_path,
    )
    path = subject.registry_directory(tmp_path) / "orphaned.json"
    before = path.read_bytes()

    resolution = subject.resolve("orphaned", state_root=tmp_path)

    assert resolution.phase is subject.Phase.INFERRED_END
    assert resolution.interruption == subject.OWNER_PROCESSES_EXITED
    assert resolution.resume_info is not None and resolution.resume_info.status == "interrupted"
    assert path.read_bytes() == before


@pytest.mark.parametrize("recorded", ["one-live", "none"], ids=["live-process", "identity-less"])
def test_running_record_with_live_process_or_without_identity_stays_running(recorded: str, tmp_path: pathlib.Path) -> None:
    owner = subject.owner_process()
    assert owner is not None
    processes = (exited_process_identity(), owner) if recorded == "one-live" else ()
    legacy_registry.publish(
        "running",
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        cwd=str(tmp_path),
        processes=processes,
        state_root=tmp_path,
    )

    resolution = subject.resolve("running", state_root=tmp_path)

    assert resolution.phase is subject.Phase.RUNNING
    assert resolution.interruption is None


def test_handoff_claim_allows_one_successor_and_survives_republish_and_release(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前任ごとの後任の予約・確定を、公開と解放で登録を置き換えても保つ。  pyfltr: allow-comment

    未起動の失敗は予約を外して次の起動を許す。
    """
    assert subject.claim_handoff("unregistered", state_root=tmp_path) == ("unregistered", None)
    legacy_registry.publish(
        "predecessor", state=legacy_registry.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=tmp_path
    )

    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("claimed", None)
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("busy", None)
    assert subject.handoff_successor("predecessor", state_root=tmp_path) is None
    assert subject.finish_handoff("predecessor", None, state_root=tmp_path) is None
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("claimed", None)
    assert subject.finish_handoff("predecessor", "successor", state_root=tmp_path) == "successor"
    assert subject.finish_handoff("predecessor", "duplicate", state_root=tmp_path) == "successor"
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("started", "successor")

    legacy_registry.publish(
        "predecessor", state=legacy_registry.PublicationState.RESULT_COMPLETED, turn_seq=2, state_root=tmp_path
    )
    assert subject.handoff_successor("predecessor", state_root=tmp_path) == "successor"
    legacy_registry.release("predecessor", reason="stopped", state_root=tmp_path)
    assert subject.handoff_successor("predecessor", state_root=tmp_path) == "successor"

    # pyfltr: allow-comment -- 予約したプロセスが消えた予約は、次の要求が取り直せる。
    legacy_registry.publish(
        "orphaned", state=legacy_registry.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=tmp_path
    )
    monkeypatch.setattr(subject, "owner_process", exited_process_identity)
    assert subject.claim_handoff("orphaned", state_root=tmp_path) == ("claimed", None)
    monkeypatch.undo()
    assert subject.claim_handoff("orphaned", state_root=tmp_path) == ("claimed", None)

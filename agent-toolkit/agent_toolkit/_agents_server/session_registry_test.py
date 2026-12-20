# テストでは状態ディレクトリ解決の内部境界を差し替える。

import asyncio
import datetime
import json
import pathlib
import typing

import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import mcp_tools, result_types, resume_waits, state, turn_state
from agent_toolkit._common import process_identity, registry_forwarding, state_paths
from agent_toolkit._common import session_registry as subject
from agent_toolkit._common import wait_schedule as _wait_schedule
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    ThreadReadBackend,
    exited_process_identity,
    install_backend,
)


@pytest.mark.parametrize("terminal", [False, True])
def test_version_one_record_is_unreadable(tmp_path: pathlib.Path, terminal: bool) -> None:
    subject.publish("old-session", state=subject.PublicationState.PENDING_RUNNING, state_root=tmp_path)
    path = subject.registry_directory(tmp_path) / "old-session.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(version=1, terminal=terminal)
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert subject.resolve("old-session", state_root=tmp_path).state is subject.Resolution.UNREADABLE


def test_publish_and_observe_terminal_state(tmp_path: pathlib.Path) -> None:
    subject.publish("child-session", state=subject.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), state_root=tmp_path)
    path = subject.registry_directory(tmp_path) / "child-session.json"
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert payload["version"] == 2
    assert payload["session_id"] == "child-session"
    assert payload["terminal"] is False
    assert payload["cwd"] == str(tmp_path.resolve())
    datetime.datetime.fromisoformat(payload["updated_at"])
    assert subject.resolve("child-session", state_root=tmp_path).state is subject.Resolution.RUNNING

    subject.publish("child-session", state=subject.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    assert subject.resolve("child-session", state_root=tmp_path).state is subject.Resolution.TERMINAL


@pytest.mark.parametrize(
    ("publication", "terminal", "status"),
    [
        (subject.PublicationState.PENDING_STARTING, False, "starting"),
        (subject.PublicationState.PENDING_RUNNING, False, "running"),
        (subject.PublicationState.PENDING_COMPLETED, False, "completed"),
        (subject.PublicationState.PENDING_FAILED, False, "failed"),
        (subject.PublicationState.PENDING_INTERRUPTED, False, "interrupted"),
        (subject.PublicationState.RESULT_COMPLETED, True, "completed"),
        (subject.PublicationState.RESULT_FAILED, True, "failed"),
        (subject.PublicationState.RESULT_INTERRUPTED, True, "interrupted"),
    ],
)
def test_publication_state_preserves_saved_and_resolved_values(
    publication: subject.PublicationState,
    terminal: bool,
    status: result_types.ResumeStatus,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    session = state.SessionState(
        "published",
        str(tmp_path),
        publish_registry=True,
        status=status,
        turn_end=turn_state.TurnEnd.COMPLETED if terminal else turn_state.TurnEnd.IN_PROGRESS,
    )

    assert subject.PublicationState.from_status(status, result_available=terminal) is publication
    assert session.publish_registration() is None

    payload = json.loads((subject.registry_directory() / "published.json").read_text(encoding="utf-8"))
    assert payload["version"] == 2
    assert payload["terminal"] is terminal
    assert payload["status"] == status
    resolution = subject.resolve(session.session_id)
    assert resolution.state is (subject.Resolution.TERMINAL if terminal else subject.Resolution.RUNNING)
    assert resolution.resume_info is not None and resolution.resume_info.status == status


@pytest.mark.parametrize("status", ["starting", "running", "unknown"])
def test_publication_rejects_unavailable_terminal_status(status: str, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError):
        subject.publish(
            "invalid", state=subject.PublicationState.from_status(status, result_available=True), state_root=tmp_path
        )
    assert not (subject.registry_directory(tmp_path) / "invalid.json").exists()


@pytest.mark.parametrize("invalid", [True, "completed", (True, "running")])
def test_publish_requires_publication_state(invalid: object, tmp_path: pathlib.Path) -> None:
    with pytest.raises(TypeError, match="state must be a PublicationState"):
        subject.publish("invalid", state=typing.cast("subject.PublicationState", invalid), state_root=tmp_path)
    assert not (subject.registry_directory(tmp_path) / "invalid.json").exists()


def test_resume_info_carries_launch_info_and_activity_times_and_accepts_legacy_record(tmp_path: pathlib.Path) -> None:
    launch_info = subject.LaunchInfo(label="lane-05-exec", prompt="依頼本文", created_at="2026-09-25T21:58:13+00:00")
    subject.publish(
        "created",
        state=subject.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        launch_info=launch_info,
        started_at="2026-09-27T14:38:32+00:00",
        session_updated_at="2026-09-27T14:39:16+00:00",
        state_root=tmp_path,
    )
    subject.publish("legacy", state=subject.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path), state_root=tmp_path)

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


def test_publish_and_observe_starting_state(tmp_path: pathlib.Path) -> None:
    subject.publish("child-session", state=subject.PublicationState.PENDING_STARTING, cwd=str(tmp_path), state_root=tmp_path)

    resolution = subject.resolve("child-session", state_root=tmp_path)

    assert resolution.state is subject.Resolution.RUNNING
    assert resolution.resume_info is not None
    assert resolution.resume_info.status == "starting"


@pytest.mark.parametrize("reason", ["retention_expired", "stopped"])
def test_release_replaces_record_with_released_state(tmp_path: pathlib.Path, reason: subject.ReleaseReason) -> None:
    subject.publish("child-session", state=subject.PublicationState.RESULT_COMPLETED, state_root=tmp_path)
    subject.release("child-session", reason=reason, state_root=tmp_path)

    resolution = subject.resolve("child-session", state_root=tmp_path)
    assert resolution.state is subject.Resolution.RELEASED
    assert resolution.released_reason == reason
    assert resolution.released_at is not None
    assert datetime.datetime.fromisoformat(resolution.released_at).tzinfo is not None
    assert resolution.resume_info is not None
    assert subject.resolve("never-registered", state_root=tmp_path).state is subject.Resolution.MISSING


def test_release_rejects_unknown_reason(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="invalid release reason"):
        subject.release("child-session", reason=typing.cast("subject.ReleaseReason", "restarted"), state_root=tmp_path)


@pytest.mark.asyncio
async def test_session_state_publishes_state_transitions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    session = state.SessionState("published-session", str(tmp_path), publish_registry=True)

    session.status = "starting"
    session.touch()
    await session.drain_registration()
    first = json.loads((subject.registry_directory() / "published-session.json").read_text(encoding="utf-8"))
    assert first["status"] == "starting"
    session.status = "running"
    session.touch()
    await session.drain_registration()
    first = json.loads((subject.registry_directory() / "published-session.json").read_text(encoding="utf-8"))
    assert first["status"] == "running"
    session.set_progress("進捗")
    await session.drain_registration()
    second = json.loads((subject.registry_directory() / "published-session.json").read_text(encoding="utf-8"))
    assert second == first

    session.status = "completed"
    session.record_turn_completed()
    session.touch()
    await session.drain_registration()
    assert subject.resolve("published-session").state is subject.Resolution.TERMINAL
    restored = subject.resolve("published-session").resume_info
    assert restored is not None
    assert restored.started_at == session.started_at
    assert restored.session_updated_at == session.updated_at


@pytest.mark.asyncio
async def test_speed_change_is_published_without_status_or_turn_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    session = state.SessionState("speed-session", str(tmp_path), publish_registry=True)
    session.touch()
    await session.drain_registration()
    initial = subject.resolve(session.session_id).resume_info
    assert initial is not None and initial.fast_mode is None
    for fast in (False, True, False):
        session.fast_mode = fast
        session.touch()
        await session.drain_registration()
        info = subject.resolve(session.session_id).resume_info
        assert info is not None and info.fast_mode is fast
        assert state.SessionResumeState.from_session(session).fast_mode is fast


@pytest.mark.asyncio
async def test_observing_wait_keeps_record_and_stop_releases_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """終了を観測した待機処理はレコードを残し、所有主体による破棄だけが解放済みへ置き換える。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(_wait_schedule, "get_wait_timeout", lambda _request_bucket: 0.0)
    subject.publish("child-session", state=subject.PublicationState.RESULT_COMPLETED, engine="codex", cwd=str(tmp_path))
    async with server_manager.AgentsServerManager(status_writer=None) as manager:
        backend = FakeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        parent = state.SessionState("parent-session", str(tmp_path), engine="codex")
        parent.live_child_session_ids.add("child-session")
        resume_waits.begin_auto_resume_wait(
            parent, {"status": "completed", "agent_message": "待機中: child-session", "error": None}
        )
        manager.sessions[parent.session_id] = parent

        await manager.wait()

        assert subject.resolve("child-session").state is subject.Resolution.TERMINAL
        assert backend.send_calls == 1
        assert "child-session" in backend.prompts[0]

        await manager.stop("child-session")

        released = subject.resolve("child-session")
        assert released.state is subject.Resolution.RELEASED
        assert released.released_reason == "stopped"
        await manager.close()


@pytest.mark.asyncio
async def test_retention_expiry_releases_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """保持期限へ到達したsessionのレコードを所有主体が解放済みへ置き換える。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    async with server_manager.AgentsServerManager(status_writer=None) as manager:
        session = state.SessionState("expiring-session", str(tmp_path), engine="codex", publish_registry=True)
        session.status = "completed"
        session.record_turn_completed()
        session.touch()
        manager.sessions[session.session_id] = session
        await session.drain_registration()
        assert subject.resolve("expiring-session").state is subject.Resolution.TERMINAL

        session.retention_deadline = asyncio.get_running_loop().time() - 1.0
        manager._expire_session(session.session_id)
        await manager._wait_for_resource_release(session.session_id)

        released = subject.resolve("expiring-session")
        assert released.state is subject.Resolution.RELEASED
        assert released.released_reason == "retention_expired"
        await manager.close()


@pytest.mark.parametrize("session_id", ["", "../child", "child/session"])
def test_registry_rejects_invalid_session_id(session_id: str, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="invalid session_id"):
        subject.publish(session_id, state=subject.PublicationState.PENDING_RUNNING, state_root=tmp_path)


def test_running_record_whose_recorded_processes_exited_resolves_as_interrupted(tmp_path: pathlib.Path) -> None:
    owner = subject.owner_process()
    assert owner is not None
    reused_pid = subject.ProcessIdentity(owner.pid, owner.create_time - 1.0, "other-generation")
    subject.publish(
        "orphaned",
        state=subject.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        processes=(exited_process_identity(), reused_pid),
        state_root=tmp_path,
    )
    path = subject.registry_directory(tmp_path) / "orphaned.json"
    before = path.read_bytes()

    resolution = subject.resolve("orphaned", state_root=tmp_path)

    assert resolution.state is subject.Resolution.TERMINAL
    assert resolution.inferred_terminal is True
    assert resolution.interruption == subject.OWNER_PROCESSES_EXITED
    assert resolution.resume_info is not None and resolution.resume_info.status == "interrupted"
    assert path.read_bytes() == before


@pytest.mark.parametrize("recorded", ["one-live", "none"], ids=["live-process", "identity-less"])
def test_running_record_with_live_process_or_without_identity_stays_running(recorded: str, tmp_path: pathlib.Path) -> None:
    owner = subject.owner_process()
    assert owner is not None
    processes = (exited_process_identity(), owner) if recorded == "one-live" else ()
    subject.publish(
        "running", state=subject.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), processes=processes, state_root=tmp_path
    )

    resolution = subject.resolve("running", state_root=tmp_path)

    assert resolution.state is subject.Resolution.RUNNING
    assert resolution.inferred_terminal is False
    assert resolution.interruption is None


def test_session_publishes_owner_and_executor_processes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    owner = subject.owner_process()
    assert owner is not None
    session = state.SessionState("published", str(tmp_path), engine="claude", publish_registry=True)
    session.attach_executor(owner.pid)
    session.touch()
    path = subject.registry_directory(tmp_path) / "published.json"
    recorded = json.loads(path.read_text(encoding="utf-8"))["processes"]
    assert [process_identity.ProcessIdentity.parse(item) for item in recorded] == [owner] * 2

    restarted = exited_process_identity()
    session.executor_process = restarted
    session.touch()
    recorded = json.loads(path.read_text(encoding="utf-8"))["processes"]
    assert recorded[1] == restarted.payload()


@pytest.mark.parametrize("record_kind", ["completed", "released", "owner-gone"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("agents_server_isolation")
async def test_resume_reservation_prevents_release_and_takeover(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_kind: str,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    identifier = "reserved-session"
    subject.publish(
        identifier,
        state=subject.PublicationState.PENDING_RUNNING
        if record_kind == "owner-gone"
        else subject.PublicationState.RESULT_COMPLETED,
        cwd=str(tmp_path),
        launch_info=subject.LaunchInfo(prompt="保存する依頼"),
        processes=(exited_process_identity(),) if record_kind == "owner-gone" else (),
        state_root=tmp_path,
    )
    if record_kind == "released":
        assert subject.release(identifier, reason="stopped", state_root=tmp_path)
    original = subject.resolve(identifier, state_root=tmp_path)
    expected_owner = original.server_instance, original.recorded_turn_seq
    assert subject.claim_resume(identifier, 0, state_root=tmp_path)
    pending = subject.resolve(identifier, state_root=tmp_path)
    assert pending.state is subject.Resolution.RUNNING and pending.resume_pending
    assert not pending.inferred_terminal
    assert pending.resume_info is not None and pending.resume_info.turn_seq == 1
    path = subject.registry_directory(tmp_path) / f"{identifier}.json"
    reserved = path.read_bytes()
    subject.publish(identifier, state=subject.PublicationState.RESULT_COMPLETED, turn_seq=0, state_root=tmp_path)
    assert not subject.release(identifier, reason="retention_expired", expected_owner=expected_owner, state_root=tmp_path)
    assert subject.release_refusal(identifier, expected_owner=expected_owner, state_root=tmp_path) == "resume_pending"
    async with server_manager.AgentsServerManager(None) as manager:
        backend = ThreadReadBackend(manager.sessions, [("old-turn", "completed")])
        install_backend(manager, "codex", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", manager)
        with pytest.raises(ValueError, match="still running"):
            await mcp_tools.show_session(identifier)
        assert not backend.read_calls and not backend.resume_calls
    assert path.read_bytes() == reserved
    subject.release_resume_claim(identifier, 0, state_root=tmp_path)
    assert not subject.resolve(identifier, state_root=tmp_path).resume_pending
    assert subject.release(identifier, reason="stopped", expected_owner=expected_owner, state_root=tmp_path)


def test_handoff_claim_allows_one_successor_and_survives_republish_and_release(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前任ごとの後任の予約・確定を、公開と解放で登録を置き換えても保つ。  pyfltr: allow-comment

    未起動の失敗は予約を外して次の起動を許す。
    """
    assert subject.claim_handoff("unregistered", state_root=tmp_path) == ("unregistered", None)
    subject.publish("predecessor", state=subject.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=tmp_path)

    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("claimed", None)
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("busy", None)
    assert subject.handoff_successor("predecessor", state_root=tmp_path) is None
    assert subject.finish_handoff("predecessor", None, state_root=tmp_path) is None
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("claimed", None)
    assert subject.finish_handoff("predecessor", "successor", state_root=tmp_path) == "successor"
    assert subject.finish_handoff("predecessor", "duplicate", state_root=tmp_path) == "successor"
    assert subject.claim_handoff("predecessor", state_root=tmp_path) == ("started", "successor")

    subject.publish("predecessor", state=subject.PublicationState.RESULT_COMPLETED, turn_seq=2, state_root=tmp_path)
    assert subject.handoff_successor("predecessor", state_root=tmp_path) == "successor"
    assert subject.release("predecessor", reason="stopped", state_root=tmp_path)
    assert subject.handoff_successor("predecessor", state_root=tmp_path) == "successor"

    # pyfltr: allow-comment -- 予約したプロセスが消えた予約は、次の要求が取り直せる。
    subject.publish("orphaned", state=subject.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=tmp_path)
    monkeypatch.setattr(subject, "owner_process", exited_process_identity)
    assert subject.claim_handoff("orphaned", state_root=tmp_path) == ("claimed", None)
    monkeypatch.undo()
    assert subject.claim_handoff("orphaned", state_root=tmp_path) == ("claimed", None)


@pytest.mark.parametrize(
    ("bound_server", "expected", "refusal"),
    [
        ("current", ("current", 1), None),
        ("elsewhere", ("current", 1), "owner_moved"),
        ("current", ("previous", 1), "server_changed"),
        ("current", ("current", 2), "turn_changed"),
    ],
)
def test_release_refusal_names_the_cause_release_used(
    tmp_path: pathlib.Path,
    bound_server: str,
    expected: tuple[str, int],
    refusal: subject.ReleaseRefusal | None,
) -> None:
    with registry_forwarding.bind(None, owner=registry_forwarding.PublicationIdentity(None, "current", None)):
        subject.publish("child", state=subject.PublicationState.RESULT_COMPLETED, turn_seq=1, state_root=tmp_path)
    with registry_forwarding.bind(None, owner=registry_forwarding.PublicationIdentity(None, bound_server, None)):
        assert subject.release_refusal("child", expected_owner=expected, state_root=tmp_path) == refusal
        released = subject.release("child", reason="stopped", expected_owner=expected, state_root=tmp_path)
    assert released is (refusal is None)

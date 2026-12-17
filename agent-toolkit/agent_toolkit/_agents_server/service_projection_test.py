"""保存の待機中に始まった登録公開を待ってから、世代間の状態をコピーする。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import os
import pathlib
import time
from typing import Any, Literal, cast

import pytest

from agent_toolkit._agents_server import (
    load_breakdown,
    retained_results,
    service_projection,
    service_state,
    service_transport,
    shared_roots,
    state,
    state_publication,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import session_layout, session_registry, status_reader


class _Codec:
    def encode(self, value: Any) -> Any:
        return value


class _Hub:
    def __init__(self, state_root: pathlib.Path, codec: Any = None) -> None:
        self.state_root = state_root
        self._codec = codec or _Codec()
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def request(self, _identity: Any, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((operation, payload))
        return {"published": [], "delivered": []}


@pytest.mark.asyncio
async def test_flush_waits_registration_started_while_draining_other_session(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = state.SessionState("first", str(tmp_path), engine="codex")
    second = state.SessionState("second", str(tmp_path), engine="codex")
    hub = _Hub(tmp_path)
    writer = service_projection.ServiceStatusWriter(
        {"first": first, "second": second},
        shared_roots.StatusFileIdentity("root", "root.json", None),
        cast(service_projection.ProjectionHub, hub),
    )
    writer._active = True
    published: list[str] = []

    async def publish_first() -> None:
        await asyncio.sleep(0)
        published.append("first")

    async def publish_second(**_kwargs: Any) -> None:

        first._registration_task = asyncio.create_task(publish_first())

    monkeypatch.setattr(second, "publish_registration_async", publish_second)
    await writer.flush_async()
    assert published == ["first"]
    assert not first.registration_pending
    assert [operation for operation, _payload in hub.requests] == ["snapshot"]
    assert [service_state.restore(item).session_id for item in hub.requests[0][1]["sessions"]] == ["first", "second"]


def _writer(hub: _Hub, sessions: dict[str, state.SessionState], **kwargs: Any) -> service_projection.ServiceStatusWriter:
    writer = service_projection.ServiceStatusWriter(
        sessions,
        shared_roots.StatusFileIdentity("root", "root.json", None),
        cast(service_projection.ProjectionHub, hub),
        **kwargs,
    )
    writer._active = True
    return writer


@pytest.mark.asyncio
async def test_retain_result_waits_registration_started_as_previous_one_finished(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = state.SessionState("first", str(tmp_path), engine="codex")
    hub = _Hub(tmp_path)
    writer = _writer(hub, {"first": session})
    published: list[str] = []

    async def publish(name: str) -> None:
        await asyncio.sleep(0)
        published.append(name)

    def start_next() -> None:
        session._registration_task = asyncio.create_task(publish("next"))

    async def previous() -> None:
        await publish("previous")

        asyncio.get_running_loop().call_soon(start_next)

    session._registration_task = asyncio.create_task(previous())
    pending_at_request: list[bool] = []
    forward = hub.request

    async def request(identity: Any, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        pending_at_request.append(session.registration_pending)
        return await forward(identity, operation, payload)

    monkeypatch.setattr(hub, "request", request)
    await writer.retain_result_async(session)
    assert [operation for operation, _payload in hub.requests] == ["result_state_async"]
    assert pending_at_request == [False]


@pytest.mark.asyncio
async def test_startup_publishes_registry_derived_resume_state_kept_as_expired(tmp_path: pathlib.Path) -> None:
    """登録簿から復元した再開状態を期限切れに持つ会話でも、起動時の状態公開が型を保って進む。

    2026-11-18、復旧に失敗した子のこの状態を符号化できず、管理サービスの起動が毎回失敗してlist・show・send_messageが使えなかった。
    """
    resume = state.RegistryResumeState(
        "child",
        str(tmp_path / "removed"),
        None,
        None,
        "claude",
        turn_seq=3,
        status="interrupted",
        result_root_session_id="root",
    )
    codec = service_state._StateCodec()
    hub = _Hub(tmp_path, codec)
    manager = AgentsServerManager(_writer(hub, {}, expired_sessions={"child": resume}))
    await manager.initialize_delegation_recovery()
    assert [operation for operation, _payload in hub.requests] == ["snapshot"]
    expired = codec.decode(json.loads(json.dumps(hub.requests[0][1]["expired"])))
    assert expired == {"child": resume}
    assert type(expired["child"]) is state.RegistryResumeState


_PARENTS = ("first-parent", "second-parent")
_FREEZE_KEYS = (("first-parent", "first.json"), ("first-parent", "root.json"), ("second-parent", "root.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("insertion_order", list(itertools.permutations(_FREEZE_KEYS)))
async def test_freeze_acquires_projection_locks_in_key_order(
    tmp_path: pathlib.Path, insertion_order: tuple[tuple[str, str], ...]
) -> None:
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    acquired = []
    released = []

    class RecordingLock(asyncio.Lock):
        def __init__(self, key: tuple[str, str]) -> None:
            super().__init__()
            self.key = key

        async def acquire(self) -> Literal[True]:
            acquired.append(self.key)
            return await super().acquire()

        def release(self) -> None:
            released.append(self.key)
            super().release()

    for key in insertion_order:
        hub._locks[key] = RecordingLock(key)

    await hub.freeze("test")

    assert acquired == list(_FREEZE_KEYS)
    assert released == list(reversed(_FREEZE_KEYS))


def _identity(parent: str) -> dict[str, Any]:
    return dataclasses.asdict(shared_roots.StatusFileIdentity(parent, "root.json", None))


async def _observed(hub: service_projection.ProjectionHub, parent: str, progress: str, effort: str | None) -> dict[str, Any]:
    session = state.SessionState(f"{parent}-child", "/work", engine="codex", effort=effort, announced=True)
    session.set_progress(progress)
    return {
        "sessions": [await service_state.snapshot(session)],
        "expired": hub._codec.encode({}),
        "published": [],
    }


async def _published_hub(tmp_path: pathlib.Path, groups: dict[str, tuple[str, str | None]]) -> service_projection.ProjectionHub:
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    process = service_transport.process_identity(os.getpid())
    for generation, version in (("old", "1.0.0"), ("new", "1.0.1")):
        registry.reserve(generation, tmp_path / generation, version)
    registry.publish("old", endpoint="old", process=process)
    hub = service_projection.ProjectionHub("new", directory)
    inventory = {
        "writers": [
            {
                "identity": _identity(parent),
                "groups": {source: await _observed(hub, parent, *value) for source, value in groups.items()},
                "published": [],
            }
            for parent in _PARENTS
        ]
    }
    await hub.seed(inventory)
    registry.publish("new", endpoint="new", process=process)
    return hub


def _displayed(tmp_path: pathlib.Path, parent: str) -> tuple[str, str | None]:
    path = session_layout.status_directory(parent, tmp_path / "agent-toolkit") / "root.json"
    [session] = json.loads(path.read_text(encoding="utf-8"))["sessions"]
    return session["progress"], session["effort"]


async def _hold_first_parent(
    hub: service_projection.ProjectionHub, monkeypatch: pytest.MonkeyPatch, release: asyncio.Event
) -> tuple[asyncio.Task, asyncio.Lock]:
    """1件目の親会話で通知の読み取りに書込主体のロックを持たせ、後続の保存と再描画をロックの順に並ばせる。"""
    key = (_PARENTS[0], "root.json")

    async def take_notices_async(session_id: str) -> list:
        del session_id
        await release.wait()
        return []

    monkeypatch.setattr(hub.writers[key], "take_notices_async", take_notices_async)
    reading = asyncio.create_task(
        hub.apply(
            {
                "identity": _identity(_PARENTS[0]),
                "source": "old",
                "operation": "take_notices_async",
                "arguments": {"session_id": f"{_PARENTS[0]}-child"},
            }
        )
    )
    lock = hub._locks[key]
    await _queued(lock, 0)
    return reading, lock


async def _queued(lock: asyncio.Lock, waiters: int) -> None:
    """ロックが保持され、指定数の要求が待つまで進める。保存と再描画の順序を待ち時間に頼らずに固定する。"""
    while not lock.locked() or len(lock._waiters or ()) < waiters:
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_publication_keeps_progress_saved_by_previous_generation_while_activating(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公開が状態表示を再適用するまでに旧世代が保存した進捗とeffortを、公開の後も表示に残す。

    2026-11-20の独立検証で、公開がロックを取る前に選んだ観測を再適用し、保存済みの進捗とeffortを空へ戻した。
    """
    hub = await _published_hub(tmp_path, {"old": ("", None)})
    release = asyncio.Event()
    async with asyncio.timeout(10):
        reading, lock = await _hold_first_parent(hub, monkeypatch, release)
        saved = await _observed(hub, _PARENTS[0], "probe-checkpoint-2", "high")
        saving = asyncio.create_task(
            hub.apply({"identity": _identity(_PARENTS[0]), "source": "old", "operation": "snapshot", "arguments": saved})
        )
        await _queued(lock, 1)
        activating = asyncio.create_task(hub.activate())
        await _queued(lock, 2)
        release.set()
        await asyncio.gather(reading, saving, activating)
    assert _displayed(tmp_path, _PARENTS[0]) == ("probe-checkpoint-2", "high")
    assert _displayed(tmp_path, _PARENTS[1]) == ("", None)


@pytest.mark.asyncio
async def test_progress_saved_while_other_generation_leaves_parent_stays_displayed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = await _published_hub(tmp_path, {"old": ("old-progress", "low"), "new": ("", None)})
    release = asyncio.Event()
    async with asyncio.timeout(10):
        reading, lock = await _hold_first_parent(hub, monkeypatch, release)
        leaving = asyncio.create_task(
            hub.apply({"identity": _identity(_PARENTS[0]), "source": "old", "operation": "deactivate", "arguments": {}})
        )
        await _queued(lock, 1)
        saved = await _observed(hub, _PARENTS[0], "probe-checkpoint-2", "high")
        saving = asyncio.create_task(
            hub.apply({"identity": _identity(_PARENTS[0]), "source": "new", "operation": "snapshot", "arguments": saved})
        )
        await _queued(lock, 2)
        release.set()
        await asyncio.gather(reading, leaving, saving)
    assert _displayed(tmp_path, _PARENTS[0]) == ("probe-checkpoint-2", "high")


@pytest.mark.asyncio
async def test_frozen_projection_preserves_exact_results_across_activation(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "services" / "agents-server"
    hub = service_projection.ProjectionHub("source", directory)
    successor = service_projection.ProjectionHub("successor", directory)
    session = state.SessionState("child", str(tmp_path), announced=True, turn_seq=1)
    identity = shared_roots.StatusFileIdentity("parent", "root.json", None)
    sender = service_projection.ServiceStatusWriter({"child": session}, identity, hub)
    try:
        await sender.activate_async()
        for seq in (1, 2):
            session.turn_seq = seq
            session.status = "completed"
            session.agent_message = f"結果{seq}"
            session.record_turn_completed()
            session.touch()
            await sender.flush_async()
        await hub.freeze("switch")
        inventory = hub.inventory()
        for seq in (1, 2):
            result, error = retained_results.take_result("parent", "child", "root.json", collector="cli", state_root=tmp_path)
            assert error is None and result is not None and result["agent_message"] == f"結果{seq}"
        await successor.seed(inventory)
        await successor.activate()
        writer = successor.writers["parent", "root.json"]
        assert writer.sessions["child"].result_delivered
        assert not writer.result_exists("child")
    finally:
        await hub.thaw("switch")
        await hub.close()
        await successor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frozen_turn", "in_slot", "saved_again", "available"),
    [(1, None, False, False), (2, None, False, False), (2, 1, False, True), (2, 2, False, False), (2, 1, True, False)],
)
async def test_legacy_inventory_after_cli_claim(
    tmp_path: pathlib.Path, frozen_turn: int, in_slot: int | None, saved_again: bool, available: bool
) -> None:
    successor = service_projection.ProjectionHub("next", tmp_path / "services" / "agents-server")
    child = state.SessionState("child", str(tmp_path), announced=True, turn_seq=frozen_turn, status="completed")
    child.agent_message = f"結果{frozen_turn}"
    child.record_turn_completed()
    child.touch()
    group = {
        "sessions": [await service_state.snapshot(child)],
        "expired": {"kind": "dict", "items": {}},
        "published": [] if frozen_turn == 1 else ["child"],
    }
    directory = session_layout.results_directory("parent", tmp_path)
    observed = {}
    if in_slot is not None:
        directory.mkdir(parents=True)
        original = directory / "child.json"
        original.write_text(json.dumps({"turn_seq": in_slot, "finalized_at": child.finalized_at if in_slot == 2 else "first"}))
        legacy_status = {"writer_process": {"pid": 123}, "sessions": [{"session_id": "child", "status": "completed"}]}
        (directory.parent / "root.json").write_text(json.dumps(legacy_status))
        observed = service_projection.observe_legacy_slots(tmp_path, "123:start")
        original.unlink()
        if saved_again:
            (directory.parent / "root.json").write_text(json.dumps({**legacy_status, "heartbeat_at": child.finalized_at}))
    try:
        inventory = {"writers": [{"identity": _identity("parent"), "groups": {"old": group}, "published": ["child"]}]}
        await successor.seed(inventory, observed=observed)
        assert not (directory / ".published").exists()
        await successor.activate()
        writer = successor.writers["parent", "root.json"]
        assert writer.sessions["child"].result_delivered is not available
        result, error = writer.take_result("child", collector="cli")
        assert error is None
        assert (result["agent_message"] if result else None) == (child.agent_message if available else None)
        await successor.activate()
        assert writer.take_result("child", collector="cli") == (None, None)
    finally:
        await successor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("already_saved", "reported_published"), [(True, False), (False, False), (False, True)])
async def test_legacy_snapshot_receipt_cannot_consume_next_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, already_saved: bool, reported_published: bool
) -> None:
    """中間版が空の旧名を見て最新turnを受領済みと返しても、その失敗診断を1回回収できる。"""
    child = state.SessionState("child", str(tmp_path), announced=True, turn_seq=2, status="failed")
    child.error = {"message": "失敗の理由"}
    child.record_turn_completed()
    child.touch()
    hub = _Hub(tmp_path, service_state._StateCodec())
    writer = _writer(hub, {"child": child})
    if already_saved:
        writer.retain_result(child)

    async def legacy_snapshot(_identity: Any, operation: str, _payload: dict) -> Any:
        if operation == "result_state_async":
            return "unpublished"
        assert operation == "snapshot"
        if reported_published:
            return {"published": ["child"], "delivered": []}
        return {"published": [], "delivered": [["child", 2, child.finalized_at]]}

    monkeypatch.setattr(hub, "request", legacy_snapshot)
    await writer.flush_async()
    assert not child.result_delivered
    result, error = writer.take_result("child", collector="cli")
    assert error is None and result is not None and result["error"] == child.error
    await writer.flush_async()
    assert child.result_delivered
    assert writer.take_result("child", collector="cli") == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["during_request", "after_response", "lost_response"])
async def test_sender_owns_result_through_legacy_snapshot(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, claim: str
) -> None:
    """旧hubが保存要求を受け取る前に確定した原本を、応答喪失や再試行をまたいでも1回だけ回収する。"""
    child = state.SessionState("child", str(tmp_path), announced=True, turn_seq=2, status="failed")
    child.error = {"message": "turn 2"}
    child.record_turn_completed()
    child.touch()
    hub = _Hub(tmp_path, service_state._StateCodec())
    writer = _writer(hub, {"child": child})
    slot = session_layout.results_directory("root", tmp_path) / "child.json"
    received = []

    def collect() -> None:
        received.append(json.loads(slot.read_text())["error"])
        slot.unlink()

    async def legacy(_identity: Any, operation: str, payload: dict) -> Any:
        if operation == "result_state_async":
            return "unpublished"
        [item] = payload["sessions"]
        view = service_state.restore(item)
        assert view.status == "failed"
        assert not view.result_available and not view.result_delivered
        if not received and claim != "after_response":
            collect()
            if claim == "lost_response":
                raise ConnectionResetError
        return {"delivered": [], "published": ["child"]}

    monkeypatch.setattr(hub, "request", legacy)
    if claim == "lost_response":
        with pytest.raises(ConnectionResetError):
            await writer.flush_async()
    else:
        await writer.flush_async()
    if claim == "after_response":
        collect()
    await writer.flush_async()
    assert received == [child.error]
    assert child.result_delivered
    assert writer.take_result("child", collector="cli") == (None, None)


@pytest.mark.asyncio
async def test_unadmitted_sender_does_not_publish_its_initial_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = state.SessionState("child", str(tmp_path), announced=True, turn_seq=1, status="completed")
    child.record_turn_completed()
    child.touch()
    hub = _Hub(tmp_path, service_state._StateCodec())
    writer = _writer(hub, {"child": child})

    async def reject(_identity: Any, _operation: str, _payload: dict) -> Any:
        raise RuntimeError("別のwriterが所有中")

    monkeypatch.setattr(hub, "request", reject)
    with pytest.raises(RuntimeError, match="別のwriter"):
        await writer.activate_async()
    assert not session_layout.results_directory("root", tmp_path).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("unchanged_count", [1, 16])
async def test_snapshot_restores_only_changed_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, unchanged_count: int
) -> None:
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    identity = shared_roots.StatusFileIdentity("root", "root.json", None)
    sessions = [
        state.SessionState(f"child-{index}", str(tmp_path), engine="codex", announced=True, status="running")
        for index in range(unchanged_count + 1)
    ]
    snapshots = [await service_state.snapshot(session) for session in sessions]
    payload = {
        "turn_receipts": True,
        "sessions": snapshots,
        "expired": hub._codec.encode({}),
        "published": [],
    }
    await hub.request(identity, "snapshot", payload)

    restored = []
    restore = service_state.restore

    def observe(item: dict) -> state.SessionState:
        session = restore(item)
        restored.append(session.session_id)
        return session

    monkeypatch.setattr(service_state, "restore", observe)
    await hub.request(identity, "snapshot", payload)
    for progress in ("作業中", "保存中", "確認中"):
        sessions[-1].set_progress(progress)
        payload = {**payload, "sessions": [*snapshots[:-1], await service_state.snapshot(sessions[-1])]}
        await hub.request(identity, "snapshot", payload)
    assert restored == [sessions[-1].session_id] * 3
    observed = json.loads(hub.writers["root", "root.json"].path.read_text(encoding="utf-8"))
    assert len(observed["sessions"]) == unchanged_count + 1
    assert observed["sessions"][-1]["progress"] == "確認中"


@pytest.mark.asyncio
async def test_heartbeat_reuses_snapshot_until_state_changes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = state.SessionState("child", str(tmp_path), engine="codex", announced=True, status="running")
    hub = _Hub(tmp_path, service_state._StateCodec())
    writer = _writer(hub, {"child": session})
    await writer.activate_async()
    snapshot = service_state.snapshot
    calls = []

    async def observe(value: state.SessionState) -> dict:
        calls.append(value.session_id)
        return await snapshot(value)

    monkeypatch.setattr(service_state, "snapshot", observe)
    try:
        await writer.flush_heartbeat()
        assert not calls
        assert hub.requests[-1] == ("snapshot_patch", {"sessions": [], "source_results": {}, "removed_source_results": []})
        session.set_progress("確認中")
        writer.schedule()
        await writer.flush_heartbeat()
        assert calls == ["child"]
        assert service_state.restore(hub.requests[-1][1]["sessions"][0]).progress == "確認中"
    finally:
        await writer.deactivate_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("unchanged_count", [1, 16])
async def test_control_save_snapshots_only_affected_sessions(tmp_path, monkeypatch, unchanged_count):
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    sessions = {
        f"child-{n}": state.SessionState(f"child-{n}", str(tmp_path), status="running", announced=True)
        for n in range(unchanged_count + 1)
    }
    updated = sessions[f"child-{unchanged_count}"]
    writer = service_projection.ServiceStatusWriter(sessions, shared_roots.StatusFileIdentity("root", "root.json", None), hub)
    await writer.activate_async()
    state_publication.add_touch_listener(writer.schedule, sessions=sessions, on_session=writer.schedule_session)
    snapshot = service_state.snapshot
    seen = []

    async def observe(session):
        seen.append(session.session_id)
        return await snapshot(session)

    monkeypatch.setattr(service_state, "snapshot", observe)
    try:
        for text in ("進捗1", "進捗2", "進捗3"):
            updated.set_progress(text)
            await writer.flush_sessions({updated.session_id})
        await asyncio.sleep(0)
        await writer.drain()
        assert seen == [updated.session_id] * 3
        displayed = json.loads(hub.writers["root", "root.json"].path.read_text(encoding="utf-8"))
        assert len(displayed["sessions"]) == unchanged_count + 1
        assert displayed["sessions"][-1]["progress"] == "進捗3"

        first = sessions["child-0"]
        first.set_progress("別の担当の進捗")
        updated.set_progress("保存済み")
        await writer.flush_sessions({updated.session_id})
        await writer._flush_pending()
        assert seen[-2:] == [updated.session_id, first.session_id]
    finally:
        state_publication.remove_touch_listener(writer.schedule)
        await writer.deactivate_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_heartbeat_observes_result_claimed_outside_service(tmp_path, monkeypatch, legacy):
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    if legacy:
        request = hub.request

        async def legacy_request(identity, operation, arguments):
            if operation == "snapshot":
                arguments = {key: val for key, val in arguments.items() if key not in ("source_results", "turn_receipts")}
            return await request(identity, operation, arguments)

        monkeypatch.setattr(hub, "request", legacy_request)
    child = state.SessionState("child", str(tmp_path), engine="codex", announced=True)
    child.status = "completed"
    child.record_turn_completed()
    child.agent_message = "結果"
    child.touch()
    writer = service_projection.ServiceStatusWriter(
        {"child": child}, shared_roots.StatusFileIdentity("root", "root.json", None), hub
    )
    await writer.activate_async()
    try:
        result, error = retained_results.take_result("root", "child", "root.json", collector="cli", state_root=tmp_path)
        assert result is not None and error is None
        assert not child.result_delivered
        await writer.flush_heartbeat()
        assert child.result_delivered
        payload = json.loads(hub.writers["root", "root.json"].path.read_text(encoding="utf-8"))
        assert not payload["sessions"]
    finally:
        await writer.deactivate_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_count", [4, 16])
async def test_running_snapshot_does_not_enumerate_old_result_slots(tmp_path, monkeypatch, unrelated_count):
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    session = state.SessionState("active", str(tmp_path), status="running", announced=True)
    writer = service_projection.ServiceStatusWriter(
        {"active": session}, shared_roots.StatusFileIdentity("root", "root.json", None), hub
    )
    directory = service_projection.shared_layout.results_directory("root", tmp_path)
    directory.mkdir(parents=True)
    for n in range(unrelated_count):
        (directory / f"held-{n}.1-test.json").write_text(
            '{"owner_status_file": "other.json", "status": "completed"}', encoding="utf-8"
        )
    await writer.activate_async()
    await writer.flush_sessions({"active"})
    glob = pathlib.Path.glob
    enumerations = []

    def observe(path, pattern, **kwargs):
        if path == directory:
            enumerations.append(pattern)
        return glob(path, pattern, **kwargs)

    monkeypatch.setattr(pathlib.Path, "glob", observe)
    try:
        for n in range(5):
            session.set_progress(f"進捗{n}")
            await writer.flush_sessions({"active"})
        assert not enumerations
    finally:
        await writer.deactivate_async()


def _rows(hub: service_projection.ProjectionHub) -> set[str]:
    path = hub.writers["root", "root.json"].path
    return {row["session_id"] for row in json.loads(path.read_text(encoding="utf-8"))["sessions"]}


@pytest.mark.asyncio
async def test_other_generation_running_rows_follow_registry_end(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧世代が残した稼働行を、登録簿の同じか後のturnの終端・解放で投影から外し、世代交代でも戻さない。 pyfltr: allow-comment

    2026-11-29、解放済みの担当5件が共有サービスのルートの投影にrunningのまま残り、再起動したように見えた。
    """
    hub = service_projection.ProjectionHub("new", tmp_path / "services" / "agents-server")
    identity = _identity("root")

    def publish(identifier: str, publication: session_registry.PublicationState, turn_seq: int) -> None:
        session_registry.publish(
            identifier,
            state=publication,
            cwd=str(tmp_path),
            turn_seq=turn_seq,
            launch_info=session_registry.LaunchInfo(prompt="作業"),
            state_root=tmp_path,
        )

    publish("released", session_registry.PublicationState.RESULT_COMPLETED, 1)
    assert session_registry.release("released", reason="retention_expired", state_root=tmp_path)
    publish("waiting", session_registry.PublicationState.PENDING_RUNNING, 1)
    publish("next-turn", session_registry.PublicationState.RESULT_COMPLETED, 1)
    old = {
        "turn_receipts": True,
        "sessions": [
            await service_state.snapshot(
                state.SessionState(identifier, str(tmp_path), engine="codex", announced=True, turn_seq=turn_seq)
            )
            for identifier, turn_seq in (("released", 1), ("waiting", 1), ("next-turn", 2))
        ],
        "expired": hub._codec.encode({}),
        "published": [],
    }
    own = {**old, "sessions": []}
    await hub.apply({"identity": identity, "source": "old", "operation": "snapshot", "arguments": old})
    assert _rows(hub) == {"waiting", "next-turn"}

    checked: list[str] = []
    end_status = status_reader.registry_end_status

    def observe(identifier: str, *args: Any) -> str | None:
        checked.append(identifier)
        return end_status(identifier, *args)

    monkeypatch.setattr(status_reader, "registry_end_status", observe)
    for _ in range(3):
        await hub.request(shared_roots.StatusFileIdentity("root", "root.json", None), "snapshot", own)
    # 変化のない通常の更新は、照合済みの行を登録簿と照合し直さない。 pyfltr: allow-comment
    assert not checked
    assert _rows(hub) == {"waiting", "next-turn"}

    # 照合の間隔が過ぎた後の通常の更新で、後から解放された行も外す。終端と判定済みの行は照合しない。 pyfltr: allow-comment
    monkeypatch.setattr(service_projection, "REGISTRY_RECHECK_SECONDS", 0.0)
    publish("waiting", session_registry.PublicationState.RESULT_COMPLETED, 1)
    assert session_registry.release("waiting", reason="retention_expired", state_root=tmp_path)
    await hub.request(shared_roots.StatusFileIdentity("root", "root.json", None), "snapshot", own)
    assert sorted(checked) == ["next-turn", "waiting"]
    assert _rows(hub) == {"next-turn"}

    successor = service_projection.ProjectionHub("newer", tmp_path / "services" / "agents-server")
    await successor.seed(hub.inventory())
    await successor.activate()
    assert _rows(successor) == {"next-turn"}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(itertools.permutations(("old-snapshot", "registry-end", "handover"))))
async def test_registry_end_converges_in_every_update_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, ...]
) -> None:
    """旧世代の稼働行の保存、登録簿の終端の公開、世代交代の全順序で、終端の前は表示し後は表示しない。 pyfltr: allow-comment"""
    monkeypatch.setattr(service_projection, "REGISTRY_RECHECK_SECONDS", 0.0)
    directory = tmp_path / "services" / "agents-server"
    hub = service_projection.ProjectionHub("new", directory)
    identity = _identity("root")
    session_registry.publish(
        "child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path), turn_seq=1, state_root=tmp_path
    )
    old = {
        "turn_receipts": True,
        "sessions": [
            await service_state.snapshot(state.SessionState("child", str(tmp_path), engine="codex", announced=True, turn_seq=1))
        ],
        "expired": hub._codec.encode({}),
        "published": [],
    }
    # 現行世代の書込主体を先に作り、旧世代の保存の前でも通常の更新と世代交代を行えるようにする。 pyfltr: allow-comment
    await hub.apply({"identity": identity, "source": "new", "operation": "snapshot", "arguments": {**old, "sessions": []}})
    ended = saved = False
    for step in order:
        if step == "old-snapshot":
            await hub.apply({"identity": identity, "source": "old", "operation": "snapshot", "arguments": old})
            saved = True
        elif step == "registry-end":
            session_registry.publish(
                "child",
                state=session_registry.PublicationState.RESULT_COMPLETED,
                cwd=str(tmp_path),
                turn_seq=1,
                state_root=tmp_path,
            )
            ended = True
        else:
            successor = service_projection.ProjectionHub(f"after-{hub.generation}", directory)
            await successor.seed(hub.inventory())
            await successor.activate()
            hub = successor
        await hub.apply(
            {"identity": identity, "source": hub.generation, "operation": "snapshot", "arguments": {**old, "sessions": []}}
        )
        assert ("child" in _rows(hub)) == (saved and not ended), order


@pytest.mark.asyncio
async def test_activation_runs_expiry_sweep_without_removing_hub_status_file(tmp_path: pathlib.Path) -> None:
    now = time.time()
    status = tmp_path / "agents-server" / "root" / "root.json"
    status.parent.mkdir(parents=True)
    status.write_text("{}", encoding="utf-8")
    orphan = session_registry.registry_directory(tmp_path) / ".locks" / "orphan.lock"
    orphan.parent.mkdir(parents=True)
    orphan.touch()
    os.utime(orphan, (now - 8 * 24 * 60 * 60, now - 8 * 24 * 60 * 60))
    writer = service_projection.ServiceStatusWriter(
        {},
        shared_roots.StatusFileIdentity("root", "root.json", None),
        cast(service_projection.ProjectionHub, _Hub(tmp_path)),
    )
    await writer.activate_async()
    assert (tmp_path / "sweeps" / "agents-server-activation").is_file()
    assert not orphan.exists()
    assert status.read_text(encoding="utf-8") == "{}"


@pytest.mark.asyncio
async def test_service_status_writer_coalesces_scheduled_progress_updates(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("child", str(tmp_path), engine="codex", announced=True, status="running")
    hub = _Hub(tmp_path)
    default_writer = service_projection.ServiceStatusWriter(
        {"child": session},
        shared_roots.StatusFileIdentity("root", "root.json", None),
        cast(service_projection.ProjectionHub, hub),
    )
    assert default_writer._aggregate_seconds == service_projection.SERVICE_AGGREGATE_SECONDS
    assert default_writer._aggregate_seconds >= 3.0

    writer = _writer(hub, {"child": session}, aggregate_seconds=0.02)
    await writer.flush_async()
    assert len(hub.requests) == 1
    for step in ("step-1", "step-2", "step-3"):
        session.set_progress(step)
        writer.schedule_session("child")
    await asyncio.sleep(0.05)
    await writer.drain()
    assert len(hub.requests) == 2


@pytest.mark.asyncio
async def test_load_by_projection_kind(tmp_path: pathlib.Path) -> None:
    hub = _Hub(tmp_path)
    sessions = {str(i): state.SessionState(str(i), str(tmp_path), engine="codex") for i in range(8)}
    writer = _writer(hub, sessions)
    totals = load_breakdown.Totals()
    with load_breakdown.CURRENT.set(totals):
        await writer.flush_async()
        await writer.flush_sessions({"2", "7"})
        await writer.flush_heartbeat()
    values = totals.rotate()
    assert values.targets == {"full": 8, "partial": 2, "heartbeat": 8, "deliveries": 0}
    assert values.calls["snapshot"] == 10
    assert values.calls["deliveries"] == 3
    assert [(op, len(payload["sessions"])) for op, payload in hub.requests] == [
        ("snapshot", 8),
        ("snapshot_patch", 2),
        ("snapshot_patch", 0),
    ]


@pytest.mark.asyncio
async def test_generation_handover_skips_result_without_end_and_keeps_others(tmp_path: pathlib.Path) -> None:
    """旧世代に終了時刻の無い終了済みsessionが残っても、新世代の受け入れと他の結果の公開を続ける。  pyfltr: allow-comment"""
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    process = service_transport.process_identity(os.getpid())
    for generation, version in (("old", "1.0.0"), ("new", "1.0.1")):
        registry.reserve(generation, tmp_path / generation, version)
    registry.publish("old", endpoint="old", process=process)
    hub = service_projection.ProjectionHub("new", directory)
    parent = "parent-missing-end"
    snapshots = []
    for session_id, finalized_at in (("missing-end", None), ("healthy", "2026-12-15T10:00:00+09:00")):
        session = state.SessionState(session_id, "/work", engine="codex", announced=True, status="completed")
        session.record_turn_completed()
        session.finalized_at = finalized_at
        snapshots.append(await service_state.snapshot(session))
    group = {
        "turn_receipts": True,
        "sessions": snapshots,
        "source_results": {},
        "expired": hub._codec.encode({}),
        "published": [],
    }
    await hub.seed({"writers": [{"identity": _identity(parent), "groups": {"old": group}, "published": []}]})
    registry.publish("new", endpoint="new", process=process)
    await hub.apply({"identity": _identity(parent), "source": "old", "operation": "snapshot", "arguments": group})

    results = session_layout.results_directory(parent, tmp_path / "agent-toolkit")
    assert json.loads((results / "healthy.json").read_text(encoding="utf-8"))["status"] == "completed"
    assert not list(results.glob("missing-end*.json"))


@pytest.mark.asyncio
async def test_partial_and_heartbeat_send_only_changed_sessions_and_match_full_render(tmp_path: pathlib.Path) -> None:
    """partial更新とheartbeatが変更sessionだけを送り、全量送信と同じ状態ファイルを保つ。  pyfltr: allow-comment"""
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("cur", tmp_path / "cur", "1.0.0")
    registry.publish("cur", endpoint="cur", process=service_transport.process_identity(os.getpid()))
    hub = service_projection.ProjectionHub("cur", directory)
    recorded: list[tuple[str, int]] = []
    original_apply = hub.apply

    async def spy_apply(payload: dict[str, Any]) -> Any:
        recorded.append((payload["operation"], len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))))
        return await original_apply(payload)

    hub.apply = spy_apply  # type: ignore[method-assign]
    sessions = {
        f"s-{i:02d}": state.SessionState(f"s-{i:02d}", "/work", engine="codex", announced=True, status="running")
        for i in range(40)
    }
    identity = shared_roots.StatusFileIdentity("root-patch", "root-patch.json", None)
    writer = service_projection.ServiceStatusWriter(sessions, identity, hub)
    writer._active = True
    await writer.flush_async()
    sessions["s-00"].set_progress("step-updated")
    await writer.flush_sessions({"s-00"})
    await writer.flush_heartbeat()

    assert [op for op, _ in recorded] == ["snapshot", "snapshot_patch", "snapshot_patch"]
    full_bytes, patch_bytes, hb_bytes = (size for _, size in recorded)
    assert patch_bytes * 10 < full_bytes
    assert hb_bytes * 20 < full_bytes

    status = json.loads(hub.writers[("root-patch", "root-patch.json")].path.read_text(encoding="utf-8"))
    by_id = {row["session_id"]: row for row in status["sessions"]}
    assert len(by_id) == 40
    assert by_id["s-00"]["progress"] == "step-updated"


@pytest.mark.asyncio
async def test_snapshot_patch_falls_back_to_full_snapshot_on_need_full_and_legacy_hub(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ベース不在（need_full）と旧世代ハブ（未対応の射影操作）で全量snapshotへフォールバックする。  pyfltr: allow-comment"""
    directory = tmp_path / "agent-toolkit" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("cur", tmp_path / "cur", "1.0.0")
    registry.publish("cur", endpoint="cur", process=service_transport.process_identity(os.getpid()))
    hub = service_projection.ProjectionHub("cur", directory)
    sessions = {"s-0": state.SessionState("s-0", "/work", engine="codex", announced=True, status="running")}
    identity = shared_roots.StatusFileIdentity("root-fb", "root-fb.json", None)
    writer = service_projection.ServiceStatusWriter(sessions, identity, hub)
    writer._active = True
    await writer.flush_async()

    hub.groups[("root-fb", "root-fb.json")].clear()
    ops: list[str] = []
    original_apply = hub.apply

    async def spy_apply(payload: dict[str, Any]) -> Any:
        ops.append(payload["operation"])
        return await original_apply(payload)

    hub.apply = spy_apply  # type: ignore[method-assign]
    sessions["s-0"].set_progress("after-reset")
    await writer.flush_sessions({"s-0"})
    assert ops == ["snapshot_patch", "snapshot"]

    legacy_ops: list[str] = []

    async def legacy_request(_identity: Any, operation: str, _arguments: dict[str, Any]) -> Any:
        legacy_ops.append(operation)
        if operation == "snapshot_patch":
            raise RuntimeError("未対応の射影操作です")
        return None

    monkeypatch.setattr(hub, "request", legacy_request)
    sessions["s-0"].set_progress("legacy-step")
    await writer.flush_sessions({"s-0"})
    assert legacy_ops == ["snapshot_patch", "snapshot"]


@pytest.mark.asyncio
async def test_pre_move_save_sends_only_selected_session_when_projection_members_match(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._agents_server.service_move_source import MoveSource

    hub = _Hub(tmp_path)
    sessions = {
        name: state.SessionState(name, str(tmp_path), engine="codex", announced=True, status="running")
        for name in ("first", "second")
    }
    writer = _writer(hub, sessions)
    manager = AgentsServerManager(writer)
    source = MoveSource(None, None, sessions["first"])
    await source.save_control_state(manager)
    sessions["first"].set_progress("moving")
    sessions["second"].set_progress("stays here")
    await source.save_control_state(manager)
    sessions["third"] = state.SessionState("third", str(tmp_path), engine="codex", announced=True, status="running")
    await source.save_control_state(manager)
    assert [op for op, _ in hub.requests] == ["snapshot", "snapshot_patch", "snapshot"]
    assert [item["session_id"]["value"] for item in hub.requests[1][1]["sessions"]] == ["first"]
    assert {item["session_id"]["value"] for item in hub.requests[2][1]["sessions"]} == set(sessions)

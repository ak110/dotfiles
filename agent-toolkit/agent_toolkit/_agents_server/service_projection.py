from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import time
from typing import Any

from agent_toolkit._agents_server import (
    load_breakdown,
    result_types,
    retained_results,
    service_rpc,
    service_state,
    service_types,
    shared_layout,
    shared_roots,
    state,
    status_descendants,
    status_file,
    turn_state,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_registry import restore_generation
from agent_toolkit._common import status_reader
from agent_toolkit._common.next_action import ActionableError

# StatusFileWriterの保存・回収状態を移譲する実装であり、同じpackageの内部契約を共有する。
from agent_toolkit._common.rejection import Check

type SlotEnds = set[tuple[str, retained_results.ResultEnd]]

REGISTRY_RECHECK_SECONDS = 60.0
"""他世代から受け取った稼働行を登録簿の終端と照合し直す間隔。後から解放された行も外す。 pyfltr: allow-comment"""


@dataclasses.dataclass
class LegacyObservation:
    projection: dict
    slots: SlotEnds


type FrozenSlots = dict[tuple[str, str], LegacyObservation]


def observe_legacy_slots(state_root: pathlib.Path, process: str) -> FrozenSlots:
    slots: FrozenSlots = {}
    pid = process.partition(":")[0]
    for root in shared_layout.list_root_session_ids(state_root):
        for path in shared_layout.list_status_files(root, state_root):
            try:
                status = status_reader.read_payload(path)
            except OSError, UnicodeError, ValueError:
                continue
            writer = status.get("writer_process")
            rows = status.get("sessions")
            if not isinstance(writer, dict) or str(writer.get("pid")) != pid or not isinstance(rows, list):
                continue
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or "turn_seq" in row
                    or row.get("status") not in ("completed", "failed", "interrupted")
                ):
                    continue
                identifier = row.get("session_id")
                if not isinstance(identifier, str) or not shared_layout.valid_session_id(identifier):
                    continue
                original = shared_layout.results_directory(root, state_root) / f"{identifier}.json"
                try:
                    end = retained_results.legacy_publication(original)
                except OSError, UnicodeError, ValueError:
                    continue
                if end is not None:
                    slots.setdefault((root, path.name), LegacyObservation(status, set())).slots.add((identifier, end))
    return slots


class _RetryProjection(Exception):
    pass


class ProjectionHub:
    def __init__(self, generation: str, directory: pathlib.Path) -> None:
        self.generation = generation
        self.registry = GenerationRegistry(directory)
        self.state_root = directory.parent.parent
        self.loop = asyncio.get_running_loop()
        self.writers: dict[tuple[str, str], status_file.StatusFileWriter] = {}
        self.groups: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._legacy_slots: dict[tuple[str, str], SlotEnds] = {}
        self._rendered: dict[tuple[str, str], dict[str, tuple[str, dict, dict]]] = {}
        self._decoded_expired: dict[tuple[str, str], dict[str, tuple[dict, dict]]] = {}
        # 他世代の稼働行ごとの照合結果（照合した行、登録簿の終了状態、照合時刻）。 pyfltr: allow-comment
        self._registry_checks: dict[tuple[str, str], dict[str, tuple[dict, str | None, float]]] = {}
        self._codec = service_state._StateCodec()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._epochs = {name: entry["epoch"] for name, entry in self.registry.generations().items()}
        self._freezes: set[str] = set()
        self._available = asyncio.Event()
        self._available.set()
        self._update_lock = asyncio.Lock()

    async def request(self, identity: shared_roots.StatusFileIdentity, operation: str, arguments: dict) -> Any:
        payload = {
            "identity": dataclasses.asdict(identity),
            "source": self.generation,
            "operation": operation,
            "arguments": arguments,
        }
        return self._codec.decode(await self.apply(payload))

    async def close(self) -> None:
        current = self.registry.current()
        failures = []
        for writer in tuple(self.writers.values()):
            try:
                await writer.drain(cancel_scheduled=True)
                if current is None or current["generation"] == self.generation:
                    await writer.deactivate_async()
            except Exception as error:  # noqa: BLE001  # 失敗を集めて回収後にまとめて再送出する
                failures.append(error)
        if failures:
            raise ExceptionGroup("射影の保存を回収できませんでした", failures)

    async def freeze(self, token: str) -> None:
        async with self._update_lock:
            if token in self._freezes:
                return
            self._freezes.add(token)
            acquired = []
            try:
                for _, lock in sorted(self._locks.items()):
                    await lock.acquire()
                    acquired.append(lock)
                for writer in tuple(self.writers.values()):
                    await writer.drain(cancel_scheduled=True)
                    async with writer._write_lock:
                        for handle in (writer._flush_handle, writer._retention_handle):
                            if handle is not None:
                                handle.cancel()
                        writer._flush_handle = writer._retention_handle = None
                self._available.clear()
            finally:
                for lock in reversed(acquired):
                    lock.release()

    async def thaw(self, token: str) -> None:
        async with self._update_lock:
            self._freezes.discard(token)
            current = self.registry.current()
            if not self._freezes or current is not None and current["generation"] != self.generation:
                self._available.set()

    def inventory(self) -> dict:
        """環境・認証を含めず、既存結果の公開管理表と観測コピーだけを渡す。  pyfltr: allow-comment"""
        return {
            "writers": [
                {
                    "identity": dataclasses.asdict(writer._identity),
                    "groups": dict(self.groups[key]),
                    "turn_receipts": True,
                    "published": list(writer._published_results),
                }
                for key, writer in self.writers.items()
            ]
        }

    async def seed(self, inventory: dict, *, observed: FrozenSlots | None = None) -> None:
        for item in inventory["writers"]:
            identity = item["identity"]
            key = identity["root_session_id"], identity["file_name"]
            await self._apply_local({"identity": identity, "operation": "seed", "arguments": item})
            if not item.get("turn_receipts"):
                self._legacy_slots[key] = await run_file_operation(
                    self._legacy_handover, self.writers[key], item, (observed or {}).get(key)
                )

    async def activate(self) -> None:
        """受付を公開した後、書込主体ごとにロックを取った時点の観測から状態ファイルを書く。

        ロックの外で選んだ観測を書くと、ロックを待つ間に旧世代が保存した進捗やeffortを古い値へ戻す。
        """
        for key in tuple(self.writers):
            async with self._locks.setdefault(key, asyncio.Lock()):
                if self.groups.get(key):
                    await self._render(key)

    async def _render(self, key: tuple[str, str]) -> dict:
        """書込主体が持つ各世代の観測を世代順に重ねて状態ファイルへ書く。呼出元は書込主体のロックを持つ。"""
        writer = self.writers[key]
        if key in self._legacy_slots:
            for identifier, end in self._legacy_slots[key]:
                await run_file_operation(retained_results.mark_published, writer._result_path(identifier), end)
            del self._legacy_slots[key]
        previous = writer.sessions
        previous_inputs = self._rendered.get(key, {})
        previous_expired = self._decoded_expired.get(key, {})
        combined: dict[str, state.SessionState] = {}
        inputs = {}
        expired: dict[str, state.SessionResumeState] = {}
        decoded_expired = {}
        ordered = sorted(self.groups[key].items(), key=lambda item: self._epochs.get(item[0], 0))
        observations = {}
        for source, group in ordered:
            published = set(group["published"])
            for item in group["sessions"]:
                identifier = item["session_id"]["value"]
                observations[identifier] = source, group, item
                if identifier not in previous and identifier in published:
                    writer._published_results.add(identifier)
            wire = group["expired"]
            cached = previous_expired.get(source)
            decoded = cached[1] if cached is not None and cached[0] == wire else self._codec.decode(wire)
            decoded_expired[source] = wire, decoded
            expired.update(decoded)
        ended = self._registry_checks.get(key, {})
        for identifier, (source, group, item) in observations.items():
            if (
                source != self.generation
                and (cached := ended.get(identifier)) is not None
                and cached[1] is not None
                and cached[0] == item
            ):
                continue
            fields = group.get("source_results", {}).get(identifier, {})
            current = source, item, fields
            prior = previous.get(identifier)
            if group.get("turn_receipts"):
                inputs[identifier] = current
                if prior is not None and previous_inputs.get(identifier) == current:
                    combined[identifier] = prior
                    continue
            session = service_state.restore({**item, **fields})
            if prior is not None and (prior.turn_seq, prior.finalized_at) == (session.turn_seq, session.finalized_at):
                session.result_delivered |= prior.result_delivered
            if (
                session.result_delivered
                and not group.get("turn_receipts")
                and await writer.result_state_async(identifier, session=session) == "published"
            ):
                session.result_delivered = False
            session.publish_registry = False
            combined[identifier] = session
        await self._drop_registry_ended(key, observations, combined, inputs)
        self._rendered[key] = inputs
        self._decoded_expired[key] = decoded_expired
        writer._sessions = combined
        writer._expired_sessions = expired
        await writer.flush_async()
        return {
            "turn_receipts": True,
            "delivered": [
                [session.session_id, session.turn_seq, session.finalized_at]
                for session in combined.values()
                if session.result_delivered
            ],
            "published": list(writer._published_results),
        }

    async def _drop_registry_ended(
        self,
        key: tuple[str, str],
        observations: dict[str, tuple[str, dict, dict]],
        combined: dict[str, state.SessionState],
        inputs: dict,
    ) -> None:
        """他世代が残した稼働行のうち、登録簿が同じか後のturnの確定済み終端・解放を示す行を投影から外す。

        pyfltr: allow-comment

        自世代の行は生存する書込主体の現在の状態なので照合しない。
        他世代の行は書込主体が消えると更新されないため、同じ行は一定間隔でだけ照合し、終端と判定した行は再照合しない。
        登録簿・セッション記録・結果は変更せず、世代を引き継いでも同じ判定で外れる。
        """
        previous = self._registry_checks.get(key, {})
        checks: dict[str, tuple[dict, str | None, float]] = {}
        now = time.monotonic()
        for identifier, (source, _group, item) in observations.items():
            if source == self.generation:
                continue
            cached = previous.get(identifier)
            if cached is not None and cached[1] is not None and cached[0] == item:
                checks[identifier] = cached
                continue
            session = combined.get(identifier)
            if session is None or session.status not in ("starting", "running"):
                continue
            if cached is not None and cached[0] == item and now - cached[2] < REGISTRY_RECHECK_SECONDS:
                checks[identifier] = cached
            else:
                end = await run_file_operation(status_reader.registry_end_status, identifier, session.turn_seq, self.state_root)
                checks[identifier] = item, end, now
            if checks[identifier][1] is not None:
                del combined[identifier]
                inputs.pop(identifier, None)
        if checks:
            self._registry_checks[key] = checks
        else:
            self._registry_checks.pop(key, None)

    def _legacy_handover(
        self, writer: status_file.StatusFileWriter, inventory: dict, observed: LegacyObservation | None
    ) -> SlotEnds:
        slots = set(observed.slots) if observed is not None else set()
        # 静止までに旧hubがもう一度保存した場合、以前見た原本とは別のturnも旧CLIへ届き得る。
        seen = set()
        if observed is not None:
            try:
                if status_reader.read_payload(writer.path) == observed.projection:
                    seen = {identifier for identifier, _ in slots}
            except OSError, UnicodeError, ValueError:
                pass
        listed = set(inventory["published"])
        latest = {}
        for source in sorted(inventory["groups"], key=lambda name: self._epochs.get(name, 0)):
            group = inventory["groups"][source]
            for item in group["sessions"]:
                identifier = item["session_id"]["value"]
                latest[identifier] = group, item
                if identifier in group["published"]:
                    listed.add(identifier)
        for identifier, (group, item) in latest.items():
            if group.get("turn_receipts"):
                continue
            session = service_state.restore(item)
            if session.finalized_at is None or not session.result_available:
                continue

            missing = (session.turn_seq, session.finalized_at) if identifier not in seen and identifier in listed else None
            if end := retained_results.legacy_publication(writer._result_path(identifier), missing=missing):
                slots.add((identifier, end))
        return slots

    async def apply(self, payload: dict) -> Any:
        while True:
            target = self.registry.current()
            if target is not None and target["generation"] != self.generation:
                try:
                    return await service_rpc.request(target, "projection", payload)
                except FileNotFoundError, ConnectionRefusedError:
                    # 受付先の世代は終了している。接続前の失敗なので配送は起きておらず、戻した受付先で保存し直せる。
                    restored = await restore_generation(self.registry)
                    if restored is None or restored["process"] == target["process"]:
                        raise
                    continue
            await self._available.wait()
            try:
                return await self._apply_local(payload)
            except _RetryProjection:
                continue

    async def _apply_local(self, payload: dict) -> Any:
        identity = shared_roots.StatusFileIdentity(**payload["identity"])
        if (
            not shared_roots.valid_session_id(identity.root_session_id)
            or not identity.file_name.endswith(".json")
            or not shared_roots.valid_session_id(identity.file_name[:-5])
            or identity.host_session_id is not None
            and not shared_roots.valid_session_id(identity.host_session_id)
        ):
            raise ValueError("射影する書込主体の識別が不正です")
        key = identity.root_session_id, identity.file_name
        async with self._locks.setdefault(key, asyncio.Lock()):
            target = self.registry.current()
            if payload["operation"] != "seed" and (
                not self._available.is_set() or target is not None and target["generation"] != self.generation
            ):
                raise _RetryProjection
            writer = self.writers.get(key)
            if writer is None:
                writer = status_file.StatusFileWriter({}, identity, state_root=self.state_root, reuse_projection_rows=True)
                if payload["operation"] != "seed" and await run_file_operation(
                    status_descendants._held_by_other_live_writer,
                    writer.path,
                ):
                    raise ActionableError(
                        Check.OWNER.explain(
                            "同じ会話の状態は別の生きた書込主体（旧MCP接続か、別の管理領域の管理サービス）が所有しています。"
                            "所有する側の仕事と結果を保持しました"
                        ),
                        next_action=(
                            "起動中の会話は所有する側（旧接続、または同じAGENT_TOOLKIT_AGENTS_SERVICE_SCOPEの管理領域）から操作する。"
                            "会話の終了後の通常起動で新しい接続・領域へ移る"
                        ),
                    )

                writer._active = True
                self.writers[key] = writer
                self.groups[key] = {}
            operation, arguments = payload["operation"], payload["arguments"]
            if operation == "seed":
                self.groups[key].update(arguments["groups"])
                writer._published_results.update(arguments["published"])
                result = None
            elif operation == "snapshot":
                self.groups[key][payload["source"]] = arguments
                result = await self._render(key)
            elif operation == "snapshot_patch":
                existing = self.groups[key].get(payload["source"])
                if existing is None:
                    return self._codec.encode({"need_full": True})
                by_id = {item["session_id"]["value"]: item for item in existing["sessions"]}
                for item in arguments["sessions"]:
                    by_id[item["session_id"]["value"]] = item
                source_results = dict(existing.get("source_results", {}))
                for identifier in arguments.get("removed_source_results", ()):
                    source_results.pop(identifier, None)
                source_results.update(arguments["source_results"])
                self.groups[key][payload["source"]] = {
                    **existing,
                    "sessions": list(by_id.values()),
                    "source_results": source_results,
                }
                result = await self._render(key)
            elif operation == "deactivate":
                self.groups[key].pop(payload["source"], None)
                if not self.groups[key]:
                    await writer.drain(cancel_scheduled=True)
                    await writer.deactivate_async()
                    self.writers.pop(key)
                    self.groups.pop(key)
                    self._legacy_slots.pop(key, None)
                    self._rendered.pop(key, None)
                    self._decoded_expired.pop(key, None)
                    self._registry_checks.pop(key, None)
                else:
                    # 残る世代の観測から、同じロックの中で書き直す。ロックを離してから書くと、その間の保存を古い値へ戻す。
                    await self._render(key)
                result = None
            elif operation in {
                "result_state_async",
                "delete_result_async",
                "take_result_async",
                "take_notices_async",
                "retain_result_async",
                "delete_wait_target",
            }:
                values = dict(arguments)
                if "session" in values:
                    item = values["session"]
                    values["session"] = (
                        service_state.restore(item["state"]) if "state" in item else self._codec.decode(item["resume"])
                    )
                if operation == "delete_wait_target":
                    result = await run_file_operation(writer.delete_wait_target, **values)
                else:
                    result = await getattr(writer, operation)(**values)
            else:
                raise ValueError("未対応の射影操作です")
            return self._codec.encode(result)


async def seed_from_previous(
    hub: ProjectionHub,
    directory: pathlib.Path,
    previous: service_types.PublishedGeneration,
    target: dict,
    token: str,
    *,
    timeout: float = 270,
) -> None:
    observed = await run_file_operation(observe_legacy_slots, directory.parent.parent, previous["process"])
    inventory = await service_rpc.request(previous, "prepare_update", {"token": token, "target": target}, timeout=timeout)
    await hub.seed(inventory, observed=observed)


SERVICE_AGGREGATE_SECONDS = 3.0


class ServiceStatusWriter(status_file.StatusFileWriter):
    def __init__(
        self,
        sessions,
        identity,
        hub: ProjectionHub,
        *,
        aggregate_seconds: float = SERVICE_AGGREGATE_SECONDS,
        **kwargs,
    ) -> None:
        super().__init__(sessions, identity, state_root=hub.state_root, aggregate_seconds=aggregate_seconds, **kwargs)
        self._hub = hub
        self._admitted = False
        self._last_snapshot: dict | None = None
        self._last_members: tuple[frozenset[str], ...] | None = None
        self._pending_deliveries: dict[str, tuple[int, str]] = {}
        self._dirty_sessions: set[str] = set()
        self._full_flush_pending = False

    async def activate_async(self) -> None:
        # 状態ファイルはハブの書き手が書くため、親の`_remove_owned_and_expired_files`は呼ばない。  pyfltr: allow-comment
        await self._sweep_expired_shared_state()
        self._active = True
        await self.flush_async()

    def schedule(self) -> None:
        self._full_flush_pending = True
        super().schedule()

    def schedule_session(self, identifier: str, /) -> None:
        self._dirty_sessions.add(identifier)
        super().schedule()

    async def _flush_pending(self) -> None:
        if self._full_flush_pending:
            await self.flush_async()
        elif self._dirty_sessions:
            await self.flush_sessions(set(self._dirty_sessions))

    async def flush_heartbeat(self) -> None:
        async with self._write_lock:
            if not self._active:
                return
            load_breakdown.request("heartbeat", len(self.sessions))
            if (
                self._last_snapshot is not None
                and self._flush_handle is None
                and not self._flush_tasks
                and not self._dirty_sessions
                and not self._full_flush_pending
                and self._last_members == self._members()
                and not any(session.registration_pending for session in self.sessions.values())
            ):
                delivered = await self._observe_deliveries()
                if delivered:
                    await self._save_snapshot(delivered)
                else:
                    await self._send_patch(
                        {"sessions": [], "source_results": {}, "removed_source_results": []},
                        self._last_snapshot,
                    )
                return
        await self.flush_async()

    def _members(self) -> tuple[frozenset[str], ...]:
        return frozenset(self.sessions), frozenset(self._recovering), frozenset(self.expired_sessions)

    async def flush_sessions(self, identifiers: set[str], /) -> None:
        async with self._write_lock:
            if not self._active:
                return
            if (
                self._last_snapshot is not None
                and self._last_members == self._members()
                and identifiers <= self.sessions.keys()
            ):
                self._dirty_sessions.difference_update(identifiers)
                await self._save_snapshot(identifiers)
                if not self._dirty_sessions and not self._full_flush_pending and self._flush_handle is not None:
                    self._flush_handle.cancel()
                    self._flush_handle = None
                return
        await self.flush_async()

    async def flush_async(self) -> None:
        async with self._write_lock:
            if not self._active:
                return
            if self._flush_handle is not None:
                self._flush_handle.cancel()
                self._flush_handle = None
            self._dirty_sessions.clear()
            self._full_flush_pending = False
            await self._save_snapshot(None)

    async def _save_snapshot(self, identifiers: set[str] | None) -> None:
        members = self._members()
        baseline = self._last_snapshot if identifiers is not None else None
        self._last_snapshot = None
        waiting = dict(self._recovering)
        if baseline is None:
            sessions = tuple(self.sessions.values())
            snapshots = {}
            source_results = {}
            pending = {}
        else:
            assert identifiers is not None
            sessions = tuple(self.sessions[key] for key in sorted(identifiers))
            snapshots = {item["session_id"]["value"]: item for item in baseline["sessions"]}
            source_results = dict(baseline["source_results"])
            pending = dict(self._pending_deliveries)
        load_breakdown.request("full" if baseline is None else "partial", len(sessions))
        for session in sessions:
            await session.drain_registration()
            await session.publish_registration_async()
        for session in sessions:
            item = await service_state.snapshot(session)
            identifier = session.session_id
            if waiting.pop(identifier, None) is not None:
                item["announced"] = self._hub._codec.encode(True)
            snapshots[identifier] = item
            pending.pop(identifier, None)
            source_results.pop(identifier, None)
            if session.finalized_at is not None and (session.result_available or session.result_delivered):
                if not session.result_delivered:
                    pending[identifier] = session.turn_seq, session.finalized_at
                source_results[identifier] = await self._prepare_result_view(item)
        if baseline is None:
            for projection in waiting.values():
                snapshots[projection.session_id] = await service_state.snapshot(projection)
        if self._admitted:
            await run_file_operation(self._expose_legacy_slots, set(self.sessions) | self.expired_sessions.keys())
        payload = {
            "turn_receipts": True,
            "source_results": source_results,
            "sessions": list(snapshots.values()),
            "expired": self._hub._codec.encode(self.expired_sessions) if baseline is None else baseline["expired"],
            "published": [],
        }
        if baseline is not None:
            assert identifiers is not None
            changed = sorted(identifiers)
            patch = {
                "sessions": [snapshots[identifier] for identifier in changed],
                "source_results": {
                    identifier: source_results[identifier] for identifier in changed if identifier in source_results
                },
                "removed_source_results": [
                    identifier
                    for identifier in changed
                    if identifier not in source_results and identifier in baseline["source_results"]
                ],
            }
            await self._send_patch(patch, payload)
        else:
            await self._hub.request(self._identity, "snapshot", payload)
        self._last_snapshot = payload
        self._last_members = members
        self._pending_deliveries = pending
        self._admitted = True
        for identifier in await self._observe_deliveries(identifiers):
            self.schedule_session(identifier)

    async def _send_patch(self, patch: dict, fallback: dict) -> None:
        try:
            response = await self._hub.request(self._identity, "snapshot_patch", patch)
        except (RuntimeError, ValueError) as error:
            if "未対応の射影操作です" not in str(error):
                raise
            await self._hub.request(self._identity, "snapshot", fallback)
            return
        if isinstance(response, dict) and response.get("need_full"):
            await self._hub.request(self._identity, "snapshot", fallback)

    async def _observe_deliveries(self, identifiers: set[str] | None = None) -> set[str]:
        delivered: set[str] = set()
        load_breakdown.request("deliveries", len(self._pending_deliveries))
        for identifier, end in tuple(self._pending_deliveries.items()):
            if identifiers is not None and identifier not in identifiers:
                continue
            session = self.sessions.get(identifier)
            if session is None or (session.turn_seq, session.finalized_at) != end or session.result_delivered:
                self._pending_deliveries.pop(identifier)
                continue
            observed = await run_file_operation(retained_results.result_state, self._result_path(identifier), end)
            if observed == "consumed" and (session.turn_seq, session.finalized_at) == end:
                session.result_delivered = True
                self._pending_deliveries.pop(identifier)
                delivered.add(identifier)
        return delivered

    async def _prepare_result_view(self, item: dict) -> dict:
        session = service_state.restore(item)
        await self._ensure_admitted(session.session_id)
        if session.result_delivered:
            await self._discard_delivered_async(session)
        else:
            await run_file_operation(
                retained_results.publish_result, self._result_path(session.session_id), self._result_payload(session)
            )
        fields = {key: item[key] for key in ("turn_end", "result_delivered", "retention_deadline")}

        item["turn_end"] = self._hub._codec.encode(turn_state.TurnEnd.IN_PROGRESS)
        item["result_delivered"] = self._hub._codec.encode(False)
        if await self.result_state_async(session.session_id, session=session) == "consumed":
            item["retention_deadline"] = self._hub._codec.encode(0.0)
        return fields

    async def _ensure_admitted(self, identifier: str) -> None:
        """初回の射影が既に終了結果を含む場合も、既存writerとの競合を確かめてから書く。"""
        if not self._admitted:
            await self._hub.request(self._identity, "result_state_async", {"session_id": identifier})
            self._admitted = True

    async def deactivate_async(self) -> None:
        self._active = False
        self._admitted = False
        self._last_snapshot = None
        self._dirty_sessions.clear()
        self._full_flush_pending = False
        for handle in (self._flush_handle, self._retention_handle):
            if handle is not None:
                handle.cancel()
        self._flush_handle = self._retention_handle = None
        await self._hub.request(self._identity, "deactivate", {})

    async def result_state_async(self, session_id: str, *, session=None) -> result_types.ResultState:

        if session is None:
            local = self.sessions.get(session_id) or self.expired_sessions.get(session_id)
            if local is None or local.finalized_at is None:
                return await self._hub.request(self._identity, "result_state_async", {"session_id": session_id})
        return await super().result_state_async(session_id, session=session)

    async def read_notices_async(self, session_id: str):
        await self._ensure_admitted(session_id)
        return await super().read_notices_async(session_id)

    async def take_notices_async(self, session_id: str):
        return await self._hub.request(self._identity, "take_notices_async", {"session_id": session_id})

    async def retain_result_async(self, session: state.SessionState | state.SessionResumeState) -> None:
        if isinstance(session, state.SessionState):
            while session.registration_pending:
                await session.drain_registration()
        await self._ensure_admitted(session.session_id)
        await super().retain_result_async(session)

    def delete_wait_target(self, session_id: str) -> None:
        # Managerは同期ファイル操作をworkerで実行する。loop上では同期RPCを待たない。
        future = asyncio.run_coroutine_threadsafe(
            self._hub.request(self._identity, "delete_wait_target", {"session_id": session_id}), self._hub.loop
        )
        future.result(timeout=270)

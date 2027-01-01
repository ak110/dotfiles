from __future__ import annotations

import collections
import contextlib
import dataclasses
import datetime
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from agent_toolkit._atk.loop import periodic, supervisor_audit, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import CommandResult, CommandState, Delivery
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._common import claude_quota_guard, codex_reserve, quota_failure
from agent_toolkit._common.stop_reasons import SUBSCRIPTION
from agent_toolkit._testing.launch_stops_support import LaunchStops

NOW = 1_800_000_000.0
_GUARD_RELEASE = 600.0
AUDIT_PAYG_SUBMISSIONS: collections.Counter[str] = collections.Counter()


@dataclasses.dataclass
class Session:
    role: str
    status: str | None = "running"
    quota: quota_failure.Failure | None = None
    turn: int = 1
    conversation: int = 1
    payg: bool = False


_ROW_ENDS = ("accepted", "not_delivered", "unconfirmed-received", "unconfirmed-lost")
_CARRIED = re.compile(r"前の伝言（([^）]*)）")


@dataclasses.dataclass
class Row:
    session: str
    text: str
    state: Delivery = Delivery.WAITING


class Choices:
    def __init__(self, prefix: tuple[int, ...]) -> None:
        self.prefix = prefix
        self.taken: list[tuple[str, int, int]] = []

    def pick(self, label: str, options: tuple[str, ...]) -> str:
        position = len(self.taken)
        index = self.prefix[position] if position < len(self.prefix) else 0
        self.taken.append((f"{label}={options[index]}", index, len(options)))
        return options[index]

    def alternatives(self) -> Iterator[tuple[int, ...]]:
        indexes = [index for _, index, _ in self.taken]
        for position in range(len(self.prefix), len(self.taken)):
            for other in range(1, self.taken[position][2]):
                yield (*indexes[:position], other)


class World(LaunchStops):
    def __init__(self) -> None:
        self.stops = []
        self.waiting = False
        self.refused: set[str] = set()
        self.now = NOW
        self.sessions: dict[str, Session] = {}
        self.keys: dict[str, str] = {}
        self.hidden: set[str] = set()
        self.replacing: dict[str, str | None] = {}
        self.entries: list[dict[str, Any]] = []
        self.delivered: set[str] = set()
        self.rows: dict[str, Row] = {}
        self.wake_deliveries: dict[str, int] = {}
        self.overlapping_wake = False
        self.conflicting_launch = False
        self.seen_running: set[str] = set()
        self.replaced_resumed = False
        self.supervisor_id = ""
        self.choices: Choices | None = None
        self.excluded: list[str] = []
        self.payg_requests: dict[str, bool] = {}
        self.state: supervisor_records.State | None = None
        self.wrong_audit_payg = False
        self.other_candidate = False
        self.claude_back = False
        self.claude_unchecked_since: float | None = None
        self.kept_recovered_wait = False
        self.periodic_done: dict[str, float] = {}
        self.commands: dict[str, str] = {}
        self.received_items: set[str] = set()
        self.overlapping_command = False
        self.draining = False
        self.lane_running = False
        self.new_work = False
        self.refused_full: set[str] = set()
        self.asked_refused = False
        self.disabled = False
        self.vacancy_failing_since: float | None = None
        self.closed_unrecovered = False
        self.last_request: tuple[str, int] | None = None
        self.relaunched = False
        self.on_save: Callable[[], None] | None = None

    def owed_items(self) -> set[str]:
        return {
            f"periodic-{run}" for run, end in self.commands.items() if end in ("handoff", "refused", "stopped", "lost-twice")
        }

    def _items_in(self, text: str) -> list[str]:
        idents = [f"end-{entry['seq']}" for entry in self.entries] + [f"periodic-{run}" for run in self.commands]
        return [ident for ident in idents if f"{ident}]" in text]

    def unadopted(self) -> bool:
        if self.last_request is None or self.state is None:
            return False
        key, generation = self.last_request
        return self.keys.get(key) in self.sessions and self.state.generation == generation

    def _pick(self, label: str, *options: str) -> str:
        return options[0] if self.choices is None else self.choices.pick(label, options)

    def _launch(self, key: str) -> str:
        role, payg = key.partition(":")[0], self.payg_requests.get(key, False)
        session = self.replacing.get(key)
        if session is None:
            session = f"s{len(self.sessions)}"
            self.conflicting_launch |= role == "orchestrator" and any(
                other.role == role and other.status is not None for other in self.sessions.values()
            )
            self.sessions[session] = Session(role, payg=payg)
        else:
            self.sessions[session] = Session(role, payg=payg, conversation=self.sessions[session].conversation + 1)
        self.keys[key] = session
        return session

    def _fail(self, key: str) -> None:
        self.keys[key] = "failed"
        previous = self.sessions.get(self.replacing.get(key) or "")
        if previous is not None and previous.status == "running":
            previous.status, previous.quota = "interrupted", None

    def _replaced(self, predecessor: str | None) -> str | None:
        if predecessor is None or self.sessions[predecessor].status is None:
            return None
        result = self._pick("replace", "conversation", "agent", "unclosed")
        if result == "conversation":
            return predecessor
        if result == "unclosed":
            raise OSError("前任を破棄できたか確かめられない")
        self.stop(predecessor)
        return None

    def start(self, key: str, arguments: Mapping[str, Any], replaces: str | None = None) -> supervisor_records.Launch:
        self.excluded = list(arguments.get("excluded_engines") or ())
        known = self.keys.get(key)
        self.new_work |= known is None and self.draining and key.startswith("audit:")
        if known is None and key.startswith("audit:"):
            self._check_audit_payg(list(arguments.get("payg_only_engines") or ()))
        if known is None and key.startswith("orchestrator:"):
            self.relaunched |= self.unadopted()
            self.last_request = (key, 0 if self.state is None else self.state.generation)
        if known is None:
            pending = None if self.state is None else self.state.pending_handoff
            self.replaced_resumed |= (
                replaces in self.seen_running
                and pending is not None
                and pending.get("kind") == supervisor_records.HANDOFF_USAGE
            )
            self.replacing[key] = self._replaced(replaces)
            options = ("started", "pending", "pending-running", "failed", "quota", "refused", "lost-response")
            skipped = list(arguments.get("excluded_engines") or ())
            if key.startswith("orchestrator:") and skipped and not self.other_candidate:
                options += ("caller-excluded",)
            if key.startswith("audit:"):
                options += ("full",)
            result = self._pick(f"start {key}", *options)
            self.refused_full.discard(key)
            if result == "full":
                self.refused_full.add(key)
                return supervisor_records.Launch("full")
            if result == "caller-excluded":
                self._fail(key)
                reasons = [{"engine": engine, "reason": "呼出元が外した"} for engine in skipped]
                return supervisor_records.Launch("failed", failure={"kind": "no_candidates", "excluded": reasons})
            if result == "refused":
                raise ConnectionRefusedError(111, "Connection refused")
            self.payg_requests[key] = "claude" in (arguments.get("payg_only_engines") or ())
            if result == "lost-response":
                self._launch(key)
                raise ValueError("起動の記録を照会できない")
            if result in ("failed", "quota"):
                self._fail(key)
                return supervisor_records.Launch("failed", failure=self._quota_failure() if result == "quota" else None)
            if result == "pending":
                self.keys[key] = "pending"
                return supervisor_records.Launch("pending")
            session = self._launch(key)
            if result == "pending-running":
                self.hidden.add(key)
                return supervisor_records.Launch("pending")
            return supervisor_records.Launch("started", session)
        if known == "failed":
            return supervisor_records.Launch("failed")
        if known == "pending":
            result = self._pick(f"status {key}", "started", "pending", "failed", "refused")
            if result == "refused":
                raise ConnectionRefusedError(111, "Connection refused")
            if result == "pending":
                return supervisor_records.Launch("pending")
            if result == "failed":
                self._fail(key)
                return supervisor_records.Launch("failed")
            return supervisor_records.Launch("started", self._launch(key))
        if key in self.hidden:
            if self._pick(f"status {key}", "started", "pending") == "pending":
                return supervisor_records.Launch("pending")
            self.hidden.discard(key)
        return supervisor_records.Launch("started", known)

    def _check_audit_payg(self, payg: list[str]) -> None:
        expected = supervisor_payg.usable(self.connection_stops(self.now), supervisor_audit.AUDIT_MODEL_TYPE)
        self.wrong_audit_payg |= payg != expected
        AUDIT_PAYG_SUBMISSIONS["従量課金あり" if payg else "従量課金なし"] += 1

    def _quota_failure(self) -> dict[str, Any]:
        release = datetime.datetime.fromtimestamp(self.now + _GUARD_RELEASE, datetime.UTC).isoformat()
        rows = {
            "claude": {"reason": claude_quota_guard.REASON_PREFIX, "resets_at": release},
            "codex": {"reason": codex_reserve.LIMIT_REASON_PREFIX},
        }
        return {"kind": "quota_exhausted", "excluded": [{"engine": engine, **row} for engine, row in rows.items()]}

    def stop(self, session_id: str) -> None:
        for row in self.rows.values():
            if row.session == session_id and row.state == Delivery.WAITING:
                self._settle_row(row, self._pick("stopped-row", *_ROW_ENDS[1:]))
        self.sessions[session_id].status = None

    discard_ended = stop

    def info(self, session_id: str) -> sv.SessionInfo:
        self.seen_running.discard(session_id)
        if self._pick("info", "ok", "unreachable") == "unreachable":
            return sv.SessionInfo(sv.UNREACHABLE)
        session = self.sessions[session_id]
        if session.status == "running" and session.quota is None:
            self.seen_running.add(session_id)
        return sv.SessionInfo(
            session.status,
            quota=session.quota,
            started_at=f"{session.conversation}-{session.turn}",
            engine="claude",
            connection="payg" if session.payg else "subscription",
        )

    def told(self, text: str) -> set[str]:
        found: set[str] = set()
        for listed in _CARRIED.findall(text):
            for ident in listed.split("、"):
                found.add(ident)
                for delivery_id, row in self.rows.items():
                    if ident == f"unconfirmed-{delivery_id.rpartition('-')[2][:12]}":
                        found |= {*self._items_in(row.text), *self.told(row.text)}
        return found

    def _receive(self, session_id: str, text: str) -> list[str]:
        ids = self._items_in(text)
        known = {*ids, *self.told(text)}
        self.received_items.update(known)
        self.delivered.update(entry["row"]["session_id"] for entry in self.entries if f"end-{entry['seq']}" in known)
        session = self.sessions[session_id]
        session.status = "running"
        session.turn += 1
        return ids

    def deliver(self, session_id: str, delivery_id: str, text: str | None) -> Delivery:
        row = self.rows.get(delivery_id)
        if row is None:
            if text is None:
                return Delivery.NOT_DELIVERED
            if self.sessions[session_id].status is None:
                return Delivery.GONE
            self.overlapping_wake |= any(other.state == Delivery.WAITING for other in self.rows.values())
            result = self._pick("deliver", *_ROW_ENDS, "waiting", "lost-response", "refused")
            if result == "refused":
                raise OSError("担当のDBへ書き込めない")
            row = self.rows[delivery_id] = Row(session_id, text)
            if result == "lost-response":
                raise OSError("担当のDBの応答がない")
        elif row.state == Delivery.WAITING:
            result = self._pick("row", *_ROW_ENDS, "waiting", "unreadable")
            if result == "unreadable":
                raise OSError("担当のDBを読めない")
        else:
            return row.state
        self._settle_row(row, result)
        return row.state

    def _settle_row(self, row: Row, result: str) -> None:
        if result == "waiting":
            return
        row.state = Delivery.UNCONFIRMED if result.startswith("unconfirmed") else Delivery(result)
        if result in ("accepted", "unconfirmed-received"):
            for ident in self._receive(row.session, row.text):
                self.wake_deliveries[ident] = self.wake_deliveries.get(ident, 0) + 1

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        if self._pick("question", "saved", "failed") == "failed":
            raise OSError(title)
        return proposal

    def close_failure(self, proposal: str, name: str | None) -> bool:
        since = self.vacancy_failing_since
        self.closed_unrecovered |= since is not None and proposal.endswith(f"/failure-vacancy-{int(since * 1000)}")
        if self._pick("resolve", "closed", "failed") == "failed":
            raise OSError(proposal)
        return True

    def apply_budget(self, budget: Mapping[str, Any], before_apply: Callable[[], None]) -> None:
        return None

    def registered_lanes(self) -> set[str] | None:
        return None

    def audit_remotes(self) -> list[place_status.RemoteState]:
        result = self._pick("remote-audit", "なし", "進行中", "照会不能")
        if result == "照会不能":
            raise OSError("照会不能")
        if result == "進行中":
            return [
                place_status.RemoteState(
                    "remote",
                    "remote",
                    place_status.RUNNING,
                    "Linux",
                    {"age": 10, "status": "running", "places": [supervisor_audit.local_key()]},
                )
            ]
        return []

    def quota_pressed(self, now: float) -> bool:
        return False

    def claude_recovered(self, limit_type: str | None, since: float) -> bool:
        del limit_type, since
        self.claude_unchecked_since = None
        return self.claude_back

    def claude_waits(self) -> dict[str, float]:
        return {
            "解除待ち" if stop.waits else "除外": stop.until
            for stop in self.connection_stops(self.now)
            if stop.engine == "claude" and stop.connection == SUBSCRIPTION
        }

    def note_claude_wait(self, before: Mapping[str, float]) -> None:
        waits = self.claude_waits()
        if not before:
            self.claude_unchecked_since = None
        checked = bool(before) and self.claude_unchecked_since is None
        self.kept_recovered_wait |= checked and self.claude_back and bool(waits.items() & before.items())
        if not waits:
            self.claude_unchecked_since = None
        elif self.claude_unchecked_since is None:
            self.claude_unchecked_since = self.now

    def vacancy(self) -> contextlib.AbstractContextManager[bool]:
        if self._pick("vacancy", "none", "failed") == "failed":
            if self.vacancy_failing_since is None:
                self.vacancy_failing_since = self.now
            raise OSError("担当のDBを読めない")
        self.vacancy_failing_since = None
        return contextlib.nullcontext(False)

    def forget_declined_starts(self) -> None:
        pass

    def publishing_place(self) -> bool:
        return True

    def start_command(self, ident: str, key: str, since: float) -> None:
        del since
        self.new_work |= self.draining and next(job.new_work for job in periodic.JOBS if job.key == key)
        self.overlapping_command |= "running" in self.commands.values()
        self.commands[ident] = self._pick("command", "running", "refused")
        if self.commands[ident] == "refused":
            raise OSError("起動できない")

    def command_result(self, ident: str) -> CommandResult | CommandState:
        end = self._pick("command-result", "nothing", "handoff", "deferred", "running", "lost")
        if end == "running":
            return CommandState.RUNNING
        if end == "lost":
            earlier = [other for run, other in self.commands.items() if run != ident]
            self.commands[ident] = "lost-twice" if earlier and earlier[-1] == "lost" else "lost"
            return CommandState.LOST
        self.commands[ident] = end
        return CommandResult(end == "handoff", "コマンドの出力", deferred=end == "deferred")

    def stop_command(self, ident: str) -> None:
        self.commands[ident] = "stopped"

    def launch_status(self, key: str) -> supervisor_records.Launch:
        self.asked_refused |= key in self.refused_full
        return self.start(key, {}) if key in self.keys else supervisor_records.Launch("failed")

    def withdraw(self, key: str, reason: str) -> bool:
        del reason
        if self.keys.get(key, "pending") != "pending":
            return False
        result = self._pick("withdraw", "withdrawn", *(("taken",) if key in self.keys else ()), "refused")
        if result == "refused":
            raise OSError("担当のDBへ書き込めない")
        if result == "taken":
            self._launch(key)
            self.hidden.add(key)
            return False
        self.keys[key] = "failed"
        return True

    def retire(self, key: str) -> None:
        raise AssertionError(key)

    def drain_remains(self) -> supervisor_records.Remains:
        if self._pick("remains", "ok", "unreachable") == "unreachable":
            return supervisor_records.Remains(None, ("担当を照会できない",))
        return supervisor_records.Remains(1, ("担当",)) if self.lane_running else supervisor_records.Remains(0)

    def disable_service(self) -> str | None:
        if self._pick("disable", "ok", "failed") == "failed":
            return "接続できない"
        self.disabled = True
        return None

    def end(self, session_id: str, status: str) -> None:
        seq = len(self.entries) + 1
        row = {"session_id": session_id, "status": status}
        self.entries.append({"seq": seq, "keys": [f"end:{session_id}:{seq}"], "recipient": self.supervisor_id, "row": row})


class Supervisor(sv.Supervisor):
    def _save(self) -> None:
        self._unsaved = False
        if isinstance(self.ops, World) and self.ops.on_save is not None:
            self.ops.on_save()

    def _housekeep(self, now: float) -> None:
        del now

    def _periodic_done(self) -> dict[str, float]:
        assert isinstance(self.ops, World)
        return self.ops.periodic_done

    def _record_command(self, key: str, at: float) -> None:
        assert isinstance(self.ops, World)
        self.ops.periodic_done[key] = at


def failure(kind: str, now: float) -> quota_failure.Failure:
    duration = 600 if kind == "running-short" else 3600
    resets = datetime.datetime.fromtimestamp(now + duration, datetime.UTC).isoformat()
    return quota_failure.Failure(
        quota_failure.USAGE_LIMIT, waits=kind != "failed-weekly", limit_type="five_hour", resets_at=resets, engine="claude"
    )


def events(world: World) -> dict[str, Callable[[World], None]]:
    def finish(session_id: str, status: str, quota: str | None = None) -> Callable[[World], None]:
        def act(target: World) -> None:
            session = target.sessions[session_id]
            session.status = status
            session.quota = None if quota is None else failure(quota, target.now)
            if status != "running":
                target.end(session_id, status)

        return act

    def worker(status: str) -> Callable[[World], None]:
        return lambda target: target.end("worker", status)

    found: dict[str, Callable[[World], None]] = {"なし": lambda _world: None}

    def restore_candidate(target: World) -> None:
        target.other_candidate = True

    def restore_claude(target: World) -> None:
        target.claude_back = True

    if world.claude_unchecked_since is not None and not world.claude_back:
        found["Claudeの枠が早く回復"] = restore_claude

    if world.waiting and not world.other_candidate:
        found["他エンジンの候補が復帰"] = restore_candidate
    if not any(entry["row"]["session_id"] == "worker" for entry in world.entries):
        found["担当の失敗"] = worker("failed")
        found["担当の正常な終了"] = worker("completed")

    def resume(session_id: str) -> Callable[[World], None]:
        def act(target: World) -> None:
            target.sessions[session_id].quota = None

        return act

    for session_id, session in world.sessions.items():
        if session.status == "running" and session.quota is not None:
            found[f"{session_id}が解除で再開"] = resume(session_id)
        if session.status != "running" or session.quota is not None:
            continue
        found[f"{session_id}({session.role})のターンの完了"] = finish(session_id, "completed")
        found[f"{session_id}({session.role})の失敗"] = finish(session_id, "failed")
        if session.role == "orchestrator":
            found[f"{session_id}の失敗（待つ上限）"] = finish(session_id, "failed", "failed-wait")
            found[f"{session_id}の失敗（待たない上限）"] = finish(session_id, "failed", "failed-weekly")
            found[f"{session_id}の会話の中の短い解除待ち"] = finish(session_id, "running", "running-short")
            found[f"{session_id}の会話の中の長い解除待ち"] = finish(session_id, "running", "running-wait")
    return found

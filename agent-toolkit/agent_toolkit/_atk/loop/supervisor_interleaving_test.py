"""スーパーバイザーの点検を、外部の操作の結果・会話の出来事・時間の経過の全ての組で進めて確かめる（有界の網羅検査）。

実際の`Supervisor`の点検を動かす。
agents_serverの操作は結果を選べる世界（`_World`）へ置き換え、工程の候補列、従量課金の可否、利用枠の観測も合成する。
到達した状態ごとに、性質の判定と、停止要求・環境の回復を試す分岐を行う。
性質、範囲、実行コマンドは`.claude/skills/process-loop-supervisor-interleavings/SKILL.md`にある。

pyfltr: allow-comment
"""

from __future__ import annotations

import collections
import contextlib
import copy
import dataclasses
import datetime
import io
import json
import os
import pathlib
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

import pytest

from agent_toolkit._atk import config_resolution, payg_launch
from agent_toolkit._atk.loop import (
    periodic,
    place_status,
    supervisor_audit,
    supervisor_limits,
    supervisor_payg,
    supervisor_records,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import CommandResult, CommandState
from agent_toolkit._common import claude_quota_guard, codex_reserve, quota_failure, service_load
from agent_toolkit._testing import interleaving_mutants
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_ALL = os.environ.get("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS") == "all"
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
    (
        "launch-query-uncaught",
        "stop-ignored",
        "stage-candidate-return-ignored",
        "command-result-dropped",
        "wake-timeout-ignored",
        "remote-audit-ignored",
    ),
)
"""既知の誤りの版。内容は`.claude/skills/process-loop-supervisor-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""
_NOW = 1_800_000_000.0
_ADVANCES = (30.0, sv.USAGE_LIMIT_WAIT_SECONDS + 1.0, supervisor_records.AUDIT_INTERVAL_SECONDS + 1.0)
_RECOVERY_STEP = 300.0
_RECOVERY_STEPS = 48
"""環境が回復してから4時間以内に、動くオーケストレーターへ全ての項目が届くことを求める。  pyfltr: allow-comment"""
_GUARD_RELEASE = 600.0
_LIMIT_RELEASE = 86400.0
_JOBS = tuple(job for job in periodic.JOBS if job.key in ("queue", periodic.EFFICIENCY_JOB))
"""コマンドで進める仕事は、処理の同じ仕事の代表として`queue`だけを動かす。  pyfltr: allow-comment"""
_AUDIT_PAYG_SUBMISSIONS: collections.Counter[str] = collections.Counter()
"""監査役の起動の送信を、従量課金の指定の有無と見限った鍵の照会で数える。全枝を数える。  pyfltr: allow-comment"""


@dataclasses.dataclass
class _Session:
    role: str
    status: str | None = "running"
    quota: quota_failure.Failure | None = None
    turn: int = 1
    payg: bool = False
    """従量課金だけで試す指定で起動したか。  pyfltr: allow-comment"""


class _Choices:
    """点検の中で選んだ結果の列。列の先は最初の選択肢を選び、残りの選択肢を後で列挙する。  pyfltr: allow-comment"""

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


class _World:
    """結果を選べるagents_server。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.now = _NOW
        self.sessions: dict[str, _Session] = {}
        self.keys: dict[str, str] = {}
        """起動の鍵から、起動した会話ID・`pending`・`failed`。  pyfltr: allow-comment"""
        self.hidden: set[str] = set()
        """会話は動いているが、照会にはまだ`pending`と答える起動の鍵。  pyfltr: allow-comment"""
        self.entries: list[dict[str, Any]] = []
        self.delivered: set[str] = set()
        self.wake_deliveries: dict[tuple[str, str], int] = {}
        self.wake_sent_to: dict[str, set[str]] = {}
        self.receipts: set[tuple[str, str]] = set()
        self.held_wake_destinations: set[str] = set()
        self.held_wake_items: set[str] = set()
        self.forwarded_held_item = False
        self.missing_predecessor_note = False
        self.conflicting_launch = False
        self.supervisor_id = ""
        self.choices: _Choices | None = None
        self.excluded: list[str] = []
        self.payg_requests: dict[str, bool] = {}
        """起動の鍵ごとに、受け付けた最初の要求がClaudeを従量課金だけで試すよう求めたか。  pyfltr: allow-comment"""
        self.state: supervisor_records.State | None = None
        """点検中のスーパーバイザーの状態。起動を受け付けた時点の従量課金の判定と照らす。  pyfltr: allow-comment"""
        self.wrong_audit_payg = False
        self.other_candidate = False
        self.periodic_done: dict[str, float] = {}
        self.commands: dict[str, str] = {}
        """起動を求められたコマンドの実行と、その結末。  pyfltr: allow-comment"""
        self.received_items: set[str] = set()
        self.overlapping_command = False

    def owed_items(self) -> set[str]:
        """オーケストレーターへ渡すと決まったコマンドの結果の項目。  pyfltr: allow-comment"""
        return {
            f"periodic-{run}" for run, end in self.commands.items() if end in ("handoff", "refused", "stopped", "lost-twice")
        }

    def _items_in(self, text: str) -> list[str]:
        idents = [f"end-{entry['seq']}" for entry in self.entries] + [f"periodic-{run}" for run in self.commands]
        return [ident for ident in idents if f"{ident}]" in text]

    def _pick(self, label: str, *options: str) -> str:
        return options[0] if self.choices is None else self.choices.pick(label, options)

    def _launch(self, key: str) -> str:
        session = f"s{len(self.sessions)}"
        self.sessions[session] = _Session(key.partition(":")[0], payg=self.payg_requests.get(key, False))
        self.keys[key] = session
        return session

    def start(self, key: str, arguments: Mapping[str, Any]) -> supervisor_records.Launch:
        self.excluded = list(arguments.get("excluded_engines") or ())
        known = self.keys.get(key)
        if known is None and key.startswith("audit:"):
            self._check_audit_payg(key, list(arguments.get("payg_only_engines") or ()))
        if known is None:
            if key.startswith("orchestrator:"):
                self.conflicting_launch |= any(
                    self.sessions[session].status is not None for session in self.held_wake_destinations
                )
            options = ("started", "pending", "pending-running", "failed", "quota", "refused", "lost-response")
            skipped = list(arguments.get("excluded_engines") or ())
            if key.startswith("orchestrator:") and skipped and not self.other_candidate:
                options += ("caller-excluded",)
            result = self._pick(f"start {key}", *options)
            if result == "caller-excluded":
                self.keys[key] = "failed"
                reasons = [{"engine": engine, "reason": "呼出元が外した"} for engine in skipped]
                return supervisor_records.Launch("failed", failure={"kind": "no_candidates", "excluded": reasons})
            if result == "refused":
                raise ConnectionRefusedError(111, "Connection refused")
            self.payg_requests[key] = "claude" in (arguments.get("payg_only_engines") or ())
            if result == "lost-response":
                self._launch(key)
                raise ValueError("起動の記録を照会できない")
            if result in ("failed", "quota"):
                self.keys[key] = "failed"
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
                self.keys[key] = "failed"
                return supervisor_records.Launch("failed")
            return supervisor_records.Launch("started", self._launch(key))
        if key in self.hidden:
            if self._pick(f"status {key}", "started", "pending") == "pending":
                return supervisor_records.Launch("pending")
            self.hidden.discard(key)
        return supervisor_records.Launch("started", known)

    def _check_audit_payg(self, key: str, payg: list[str]) -> None:
        """受付に記録の無い監査役の起動が、その時点で従量課金を使えるengineだけに従量課金を指定するか。

        見限った鍵の照会から現れた監査役は破棄するため、従量課金を指定しない。  pyfltr: allow-comment
        """
        assert self.state is not None
        abandoned = key in self.state.audit_abandoned
        expected = [] if abandoned else supervisor_payg.usable(self.state, self.now, supervisor_audit.AUDIT_MODEL_TYPE)
        self.wrong_audit_payg |= payg != expected
        _AUDIT_PAYG_SUBMISSIONS["見限り" if abandoned else ("従量課金あり" if payg else "従量課金なし")] += 1

    def _quota_failure(self) -> dict[str, Any]:
        release = datetime.datetime.fromtimestamp(self.now + _GUARD_RELEASE, datetime.UTC).isoformat()
        rows = {
            "claude": {"reason": claude_quota_guard.REASON_PREFIX, "resets_at": release},
            "codex": {"reason": codex_reserve.LIMIT_REASON_PREFIX},
        }
        return {"kind": "quota_exhausted", "excluded": [{"engine": engine, **row} for engine, row in rows.items()]}

    def stop(self, session_id: str) -> None:
        self.sessions[session_id].status = None

    def info(self, session_id: str) -> sv.SessionInfo:
        if self._pick("info", "ok", "unreachable") == "unreachable":
            return sv.SessionInfo(sv.UNREACHABLE)
        session = self.sessions[session_id]
        return sv.SessionInfo(
            session.status,
            quota=session.quota,
            started_at=str(session.turn),
            engine="claude",
            connection="payg" if session.payg else "subscription",
        )

    def _receive(self, session_id: str, text: str) -> list[str]:
        ids = self._items_in(text)
        self.received_items.update(ids)
        self.forwarded_held_item |= any(ident in self.held_wake_items for ident in ids)
        for ident in ids:
            previous = self.wake_sent_to.get(ident, set()) - {session_id}
            if previous and not any(f"前任（{pred}）へ送ったが受理を確かめられなかった" in text for pred in previous):
                self.missing_predecessor_note = True
        self.delivered.update(entry["row"]["session_id"] for entry in self.entries if f"end-{entry['seq']}]" in text)
        session = self.sessions[session_id]
        session.status = "running"
        session.turn += 1
        return ids

    def send(self, session_id: str, text: str) -> str | None:
        session = self.sessions[session_id]
        if session.status is None:
            return supervisor_records.UNRESUMABLE
        result = self._pick("send", "reply_started", sv.SEND_FAILED, "timed_out", "reply_failed")
        if result == "reply_started":
            self._receive(session_id, text)
        return result

    def send_wake(self, session_id: str, text: str, delivery_id: str) -> supervisor_records.WakeResult:
        if self.sessions[session_id].status is None:
            return supervisor_records.WakeResult.HANDOFF
        kind = self._pick("wake", "reply_started", "reply_handoff_required", sv.SEND_FAILED, "timed_out", "lost_response")
        sent_ids = self._items_in(text)
        if kind in ("timed_out", "lost_response"):
            for ident in sent_ids:
                self.wake_sent_to.setdefault(ident, set()).add(session_id)
        if kind in ("reply_started", "lost_response"):
            for ident in self._receive(session_id, text):
                key = (session_id, ident)
                self.wake_deliveries[key] = self.wake_deliveries.get(key, 0) + 1
            self.receipts.add((session_id, delivery_id))
        return supervisor_records.wake_result(kind)

    def wake_status(self, session_id: str, delivery_id: str) -> supervisor_records.WakeResult:
        if self.sessions[session_id].status is None:
            return supervisor_records.WakeResult.UNCONFIRMED
        if (session_id, delivery_id) not in self.receipts or self._pick("receipt", "accepted", "unreachable") == "unreachable":
            return supervisor_records.WakeResult.UNCONFIRMED
        return supervisor_records.WakeResult.ACCEPTED

    def release_predecessor(self, session_id: str) -> bool:
        if self.sessions[session_id].status in ("running", "pending", "starting"):
            return False
        if self._pick("release", "released", "writer_busy") == "writer_busy":
            return False
        self.stop(session_id)
        return True

    def take_over_children(self, predecessor: str) -> str | None:
        del predecessor
        return "service_unreachable" if self._pick("take_over", "done", "failed") == "failed" else None

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return list(self.entries)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        if self._pick("question", "saved", "failed") == "failed":
            raise OSError(title)
        return proposal

    def close_failure(self, proposal: str, name: str | None) -> None:
        if self._pick("resolve", "closed", "failed") == "failed":
            raise OSError(proposal)

    def read_service_load(self) -> service_load.Snapshot | None:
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

    def publishing_place(self) -> bool:
        return True

    def start_command(self, ident: str, key: str, since: float) -> None:
        del key, since
        self.overlapping_command |= "running" in self.commands.values()
        self.commands[ident] = self._pick("command", "running", "refused")
        if self.commands[ident] == "refused":
            raise OSError("起動できない")

    def command_result(self, ident: str) -> CommandResult | CommandState:
        end = self._pick("command-result", "nothing", "handoff", "running", "lost")
        if end == "running":
            return CommandState.RUNNING
        if end == "lost":
            earlier = [other for run, other in self.commands.items() if run != ident]
            self.commands[ident] = "lost-twice" if earlier and earlier[-1] == "lost" else "lost"
            return CommandState.LOST
        self.commands[ident] = end
        return CommandResult(end == "handoff", "コマンドの出力")

    def stop_command(self, ident: str) -> None:
        self.commands[ident] = "stopped"

    def end(self, session_id: str, status: str) -> None:
        seq = len(self.entries) + 1
        row = {"session_id": session_id, "status": status}
        self.entries.append({"seq": seq, "keys": [f"end:{session_id}:{seq}"], "recipient": self.supervisor_id, "row": row})


class _Supervisor(sv.Supervisor):
    """保存と片付けを省いた点検。保存の途中で落ちた時の復帰は`supervisor_delivery_test`が確かめる。  pyfltr: allow-comment"""

    def _save(self) -> None:
        pass

    def _housekeep(self, now: float) -> None:
        del now

    # 実施の記録は状態の外のファイルにあり、枝の間で混ざるため、世界に持たせる。  # pyfltr: allow-comment
    def _periodic_done(self) -> dict[str, float]:
        assert isinstance(self.ops, _World)
        return self.ops.periodic_done

    def _record_command(self, key: str, at: float) -> None:
        assert isinstance(self.ops, _World)
        self.ops.periodic_done[key] = at


def _failure(kind: str, now: float) -> quota_failure.Failure:
    duration = 600 if kind == "running-short" else 3600
    resets = datetime.datetime.fromtimestamp(now + duration, datetime.UTC).isoformat()
    return quota_failure.Failure(
        quota_failure.USAGE_LIMIT, waits=kind != "failed-weekly", limit_type="five_hour", resets_at=resets, engine="claude"
    )


def _events(world: _World) -> dict[str, Callable[[_World], None]]:
    """次の点検までに起こりうる出来事。1回に1つだけ起こす。  pyfltr: allow-comment"""

    def finish(session_id: str, status: str, quota: str | None = None) -> Callable[[_World], None]:
        def act(target: _World) -> None:
            session = target.sessions[session_id]
            session.status = status
            session.quota = None if quota is None else _failure(quota, target.now)
            if status != "running":
                target.end(session_id, status)

        return act

    def worker(status: str) -> Callable[[_World], None]:
        return lambda target: target.end("worker", status)

    events: dict[str, Callable[[_World], None]] = {"なし": lambda _world: None}

    def restore_candidate(target: _World) -> None:
        target.other_candidate = True

    if world.state is not None and world.state.launch_wait_candidates is not None and not world.other_candidate:
        events["他エンジンの候補が復帰"] = restore_candidate
    if not any(entry["row"]["session_id"] == "worker" for entry in world.entries):
        # 失敗はすぐに起こし、正常な終了は期限まで他の契機を待つ。  # pyfltr: allow-comment
        events["担当の失敗"] = worker("failed")
        events["担当の正常な終了"] = worker("completed")
    for session_id, session in world.sessions.items():
        if session.status != "running" or session.quota is not None:
            continue
        events[f"{session_id}({session.role})のturnの完了"] = finish(session_id, "completed")
        events[f"{session_id}({session.role})の失敗"] = finish(session_id, "failed")
        if session.role == "orchestrator":
            events[f"{session_id}の失敗（待つ上限）"] = finish(session_id, "failed", "failed-wait")
            events[f"{session_id}の失敗（待たない上限）"] = finish(session_id, "failed", "failed-weekly")
            events[f"{session_id}の会話の中の短い解除待ち"] = finish(session_id, "running", "running-short")
            events[f"{session_id}の会話の中の長い解除待ち"] = finish(session_id, "running", "running-wait")
    return events


@dataclasses.dataclass
class _Node:
    state: supervisor_records.State
    world: _World
    trace: tuple[str, ...]
    deviations: int = 0
    """起こした出来事と、成功以外を選んだ外部の操作の数。  pyfltr: allow-comment"""


class _Explorer:
    def __init__(self, directory: pathlib.Path) -> None:
        self.supervisor = _Supervisor(directory, _World())
        self.directory = directory
        self.violations: dict[str, tuple[str, ...]] = {}
        self.outcomes: dict[str, int] = {}
        self.steps = 0

    def _step(self, node: _Node) -> sv.Outcome:
        """`node`の状態と世界をその場で1回進める。  pyfltr: allow-comment"""
        self.steps += 1
        self.supervisor.state = node.state
        self.supervisor.ops = node.world
        node.world.supervisor_id = node.state.supervisor_id
        node.world.state = node.state
        node.world.held_wake_destinations = (
            {node.state.orchestrator} if node.state.wake_release_required and node.state.orchestrator else set()
        )
        node.world.held_wake_items = {
            item
            for attempt in node.state.wake_attempts.values()
            if attempt["session"] == node.state.orchestrator
            for item in attempt["items"]
        }
        # 点検の間隔を空けるための手元の記録は状態の外にあり、枝の間で混ざる。毎回確かめる側に寄せる。  # pyfltr: allow-comment
        self.supervisor._payg_checked_at = float("-inf")  # noqa: SLF001
        outcome = self.supervisor.step(node.world.now, "gen")
        node.state = self.supervisor.state
        return outcome

    def _branches(
        self, node: _Node, advance: float, event: str, *, limit: int | None = None
    ) -> Iterator[tuple[_Node, sv.Outcome, _Choices]]:
        if limit is not None and node.deviations + (event != "なし") > limit:
            return
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            choices = _Choices(prefixes.pop())
            child = copy.deepcopy(node)
            child.world.now += advance
            _events(child.world)[event](child.world)
            child.world.choices = choices
            outcome = self._step(child)
            child.world.choices = None
            results = ", ".join(label for label, _, _ in choices.taken) or "外部の操作なし"
            child.trace = (*node.trace, f"{advance:.0f}秒後、{event}: {results}")
            for label, _, _ in choices.taken:
                kind = label.split()[0].split(":")[0] + "=" + label.rpartition("=")[2]
                self.outcomes[kind] = self.outcomes.get(kind, 0) + 1
            child.deviations += (event != "なし") + sum(index > 0 for _, index, _ in choices.taken)
            if limit is None or child.deviations < limit:
                prefixes.extend(choices.alternatives())
            yield child, outcome, choices

    def _violate(self, name: str, node: _Node) -> None:
        current = self.violations.get(name)
        if current is None or len(node.trace) < len(current):
            self.violations[name] = node.trace

    def _judge(self, node: _Node) -> None:
        st, world = node.state, node.world
        if sv.STEP in st.failure_streaks:
            self._violate("性質1: 点検が想定外の例外を出した", node)
        unresolved = {
            world.keys.get(key) for key in (f"orchestrator:{st.launch_attempt}", f"audit:{st.audit_attempt}", *st.abandoned)
        } | {world.keys.get(key) for key in st.audit_abandoned}
        for session_id, session in world.sessions.items():
            if session.status is not None and session_id not in {st.orchestrator, st.audit_session} | unresolved:
                paused = session.role == "orchestrator" and st.failure_pause_until is not None
                if not paused:
                    self._violate(f"性質2: 誰も持たない{session.role}の会話が残った", node)
        # 起動の結果が未確定の会話は、確定した時に項目から除く。  # pyfltr: allow-comment
        if any(item.get("session") in world.sessions.keys() - unresolved for item in st.pending):
            self._violate("性質3: オーケストレーターか監査役の終了を担当の項目にした", node)
        ended = {entry["row"]["session_id"] for entry in world.entries if entry["seq"] <= st.ingested}
        if st.audit_session in ended and not st.audit_ended:
            self._violate("性質4: 監査役の終了を受け取らなかった", node)
        if "worker" in ended - world.delivered and not any(item.get("session") == "worker" for item in st.pending):
            self._violate("性質5: 担当の終了が失われた", node)

        # 待つ上限（`usage_limit_until`）は、従量課金より解除の待ちを優先する仕様のため含めない。  # pyfltr: allow-comment
        if st.launch_wait_until is not None and st.launch_wait_until > world.now and supervisor_payg.usable(st, world.now):
            self._violate("性質8: 従量課金で起動できるのに、使える候補が無いとして待った", node)

        if st.launch_wait_until is not None and st.launch_wait_candidates == [] and world.other_candidate:
            self._violate("性質12: 他エンジンの候補が復帰しても起動を試さなかった", node)

        if (
            world.forwarded_held_item
            or world.missing_predecessor_note
            or any(count > 1 for count in world.wake_deliveries.values())
        ):
            self._violate("性質9: 同じ宛先へ二重に届けた、又は退いた宛先の確証待ちの注記が欠けた", node)
        if world.conflicting_launch:
            self._violate("性質10: 判定保留の起こしの前任の解放より先に後任を起動した", node)
        if world.wrong_audit_payg:
            self._violate("性質11: 監査役の起動の従量課金の指定が、その時点の判定と一致しない", node)
        items = {item["id"] for item in st.pending}
        made = {f"periodic-{run}" for run in world.commands} & (items | world.received_items)
        if world.overlapping_command or made - world.owed_items() or world.owed_items() - made:
            self._violate("性質13: コマンドを重ねて動かした、渡すと決まった結果を失った、又は不要な結果を渡した", node)

    def _probe_stop(self, node: _Node) -> None:
        """停止要求を置いて次の点検を行う。モデルのturnが進む間と、1回目の照会の失敗だけは続けてよい。  pyfltr: allow-comment"""
        stop = self.directory / "stop.json"
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            child = copy.deepcopy(node)
            child.world.now += _ADVANCES[0]
            child.world.choices = choices = _Choices(prefixes.pop())
            first_unreachable = sv.INFO not in child.state.failure_streaks
            stop.write_text("{}", encoding="utf-8")
            outcome = self._step(child)
            prefixes.extend(choices.alternatives())
            session = child.world.sessions.get(child.state.orchestrator or "")
            in_turn = session is not None and session.status == "running" and session.quota is None
            unreachable = any(label == "info=unreachable" for label, _, _ in choices.taken) and first_unreachable
            if outcome != "stop" and not in_turn and not unreachable:
                child.trace = (*node.trace, "停止要求: " + ", ".join(label for label, _, _ in choices.taken))
                self._violate("性質6: 停止要求に従わなかった", child)
        stop.unlink(missing_ok=True)

    def _probe_recovery(self, node: _Node) -> None:
        """以後の外部の操作が全て成功し、動く会話のturnが毎回終わる時、期限内に届け終えること。  pyfltr: allow-comment"""
        child = copy.deepcopy(node)
        child.world.hidden.clear()
        child.world.end("probe", "completed")
        for _ in range(_RECOVERY_STEPS):
            child.world.now += _RECOVERY_STEP
            current = child.world.sessions.get(child.state.orchestrator or "")
            if current is not None and current.status == "running" and current.quota is None:
                current.status = "completed"
            self._step(child)
            current = child.world.sessions.get(child.state.orchestrator or "")
            has_worker = any(entry["row"]["session_id"] == "worker" for entry in child.world.entries)
            retired_wakes = any(
                attempt["session"] != child.state.orchestrator for attempt in child.state.wake_attempts.values()
            )
            owed = child.world.owed_items() - child.world.received_items
            if (
                "probe" in child.world.delivered
                and (not has_worker or "worker" in child.world.delivered)
                and not owed
                and not retired_wakes
                and current is not None
                and current.status == "running"
            ):
                return
        child.trace = (*node.trace, "以後の外部の操作は全て成功")
        self._violate("性質7: 環境が回復しても、オーケストレーターへ項目が届かなかった", child)

    def _probe_handoff_recovery(self, node: _Node) -> None:
        """確証待ちを抱えたまま交代した時、解放済み前任宛ての確証待ちを打ち切り後任へ届け終えること。  pyfltr: allow-comment"""
        if not node.state.wake_attempts or node.state.orchestrator is None:
            return
        predecessor = node.state.orchestrator
        child = copy.deepcopy(node)
        child.world.hidden.clear()
        handoff = self.directory / "handoff.json"
        handoff.write_text(json.dumps({"session_id": predecessor, "note": "回復確認の交代"}), encoding="utf-8")
        try:
            for _ in range(_RECOVERY_STEPS):
                child.world.now += _RECOVERY_STEP
                current = child.world.sessions.get(child.state.orchestrator or "")
                if current is not None and current.status == "running" and current.quota is None:
                    current.status = "completed"
                self._step(child)
                self._judge(child)
                current = child.world.sessions.get(child.state.orchestrator or "")
                has_worker = any(entry["row"]["session_id"] == "worker" for entry in child.world.entries)
                retired_wakes = any(
                    attempt["session"] != child.state.orchestrator for attempt in child.state.wake_attempts.values()
                )
                if (
                    child.state.orchestrator not in (None, predecessor)
                    and not retired_wakes
                    and (not has_worker or "worker" in child.world.delivered)
                    and child.world.owed_items() <= child.world.received_items
                    and current is not None
                    and current.status == "running"
                ):
                    return
        finally:
            handoff.unlink(missing_ok=True)
        child.trace = (*node.trace, f"交代({predecessor}→後任)後に以後の外部の操作は全て成功")
        self._violate("性質7: 交代後に退いた宛先の確証待ちが打ち切られず、後任へ項目が届かなかった", child)

    def explore(self, depth: int, deviations: int) -> int:
        """点検`depth`回までの列のうち、出来事と失敗が合わせて`deviations`個以内のものを全て調べる。  pyfltr: allow-comment"""
        initial = _Node(self.supervisor.state, _World(), ())
        initial.world.supervisor_id = initial.state.supervisor_id
        seen = {_fingerprint(initial): 0}
        frontier = [initial]
        for level in range(depth):
            following = []
            for node in frontier:
                for advance in _ADVANCES if level else (0.0,):
                    for event in _events(node.world):
                        for child, _outcome, _choices in self._branches(node, advance, event, limit=deviations):
                            mark = _fingerprint(child)
                            known = seen.get(mark)
                            if known is not None and known <= child.deviations:
                                continue
                            seen[mark] = child.deviations
                            following.append(child)
                            if known is None:
                                self._judge(child)
                                self._probe_stop(child)
                                self._probe_recovery(child)
                                self._probe_handoff_recovery(child)
            frontier = following
        return len(seen)


def _fingerprint(node: _Node) -> str:
    """同じ振る舞いをする状態を1つにまとめる鍵。時刻は今からの差にし、履歴の表示だけに使う値を除く。  pyfltr: allow-comment"""
    raw = dataclasses.asdict(node.state)
    for name in (
        "supervisor_id",
        "orchestrators",
        "generation",
        "wake_sequence",
        "last_periodic_at",
        "last_decision_at",
        "delivered_queue",
        "last_throughput",
        "audit_succeeded_at",
        "audit_failure_count",
        "audit_last_failure_at",
        "audit_last_failure_reason",
        "failure_pause_cause",
        "auth_stops",
        "distribution_update_attempted",
        "distribution_update_status",
    ):
        raw.pop(name)

    def relative(value: Any) -> Any:
        if isinstance(value, float) and value > _NOW / 2:
            return round(value - node.world.now)
        if isinstance(value, dict):
            return {str(key): relative(item) for key, item in value.items()}
        return [relative(item) for item in value] if isinstance(value, (list, tuple)) else value

    world = node.world
    raw["wake_attempts"] = [
        (attempt, (attempt["session"], ident) in world.receipts) for ident, attempt in node.state.wake_attempts.items()
    ]
    sessions = {
        key: (item.role, item.status, item.turn, item.payg, _resets(item, world.now)) for key, item in world.sessions.items()
    }
    rows = [(entry["seq"], entry["row"]) for entry in world.entries]
    undelivered = {
        run: end for run, end in world.commands.items() if end != "nothing" and f"periodic-{run}" not in world.received_items
    }
    text = json.dumps(
        [
            relative(raw),
            sessions,
            world.keys,
            world.payg_requests,
            sorted(world.hidden),
            rows,
            sorted(world.delivered),
            sorted((f"{session}:{ident}", count) for (session, ident), count in world.wake_deliveries.items()),
            sorted((ident, sorted(sessions)) for ident, sessions in world.wake_sent_to.items()),
            world.forwarded_held_item,
            world.missing_predecessor_note,
            world.conflicting_launch,
            world.wrong_audit_payg,
            world.other_candidate,
            relative(world.periodic_done),
            undelivered,
            world.overlapping_command,
        ],
        sort_keys=True,
        default=str,
    )
    # 実行と項目の識別子は、起動の時刻を含む。  # pyfltr: allow-comment
    return re.sub(r"(?<=queue-)\d+", lambda found: str(int(found[0]) - round(world.now)), text)


def _resets(session: _Session, now: float) -> tuple[bool, int] | None:
    if session.quota is None:
        return None
    return session.quota.waits, round((session.quota.resets() or now) - now)


def _mutate(monkeypatch: pytest.MonkeyPatch) -> None:
    """既知の誤りを`Supervisor`へ当てる。

    pyfltr: allow-comment
    """
    if _MUTANT == "launch-query-uncaught":

        def uncaught(_real: Any) -> Any:
            def query_launch(
                supervisor: sv.Supervisor, _now: float, key: str, arguments: supervisor_records.LaunchArguments
            ) -> supervisor_records.Launch | None:
                return supervisor.ops.start(key, arguments)

            return query_launch

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_query_launch", _MUTANT, uncaught)
    elif _MUTANT == "wake-timeout-ignored":
        interleaving_mutants.replace(
            monkeypatch, sv.Supervisor, "_wake_receipt_expired", _MUTANT, lambda _real: lambda *_args: False
        )
    elif _MUTANT == "remote-audit-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_plan_audit", _MUTANT, lambda _real: lambda *_args: True)
    elif _MUTANT == "stop-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_take_stop", _MUTANT, lambda _real: lambda _supervisor: False)
    elif _MUTANT == "stage-candidate-return-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_stage_candidates", _MUTANT, lambda _real: lambda *_args: [])
    elif _MUTANT == "command-result-dropped":

        def dropped(real: Any) -> Any:
            return lambda supervisor, key, _result: real(supervisor, key, CommandResult(False))

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_finish_command", _MUTANT, dropped)


def _stage_candidates_for_test(explorer: _Explorer, filtered: list[str] | None = None) -> tuple[str, str]:
    world = explorer.supervisor.ops
    assert isinstance(world, _World)
    if world.other_candidate:
        return "claude:opus,codex:gpt-6.3-astra", "user"
    if filtered is not None:
        filtered.append("codex:gpt-6.3-astra")
    return "claude:opus", "user"


def _mock_stage_candidates(explorer: _Explorer, monkeypatch: pytest.MonkeyPatch) -> None:
    def stage_candidates(_stage: str, *, filtered: list[str] | None = None) -> tuple[str, str]:
        return _stage_candidates_for_test(explorer, filtered)

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    monkeypatch.setattr(supervisor_audit, "_paced", lambda _now: False)
    monkeypatch.setattr(supervisor_audit, "_execution_exhausted", lambda _now: False)
    monkeypatch.setattr(sv.supervisor_budget, "proposal", lambda: None)


def test_sequences_from_caller_only_wait_check_candidate_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = _Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT == "stage-candidate-return-ignored":
        _mutate(monkeypatch)
    state = explorer.supervisor.state
    state.rejected_engines = {"claude": _NOW + 3600}
    state.launch_wait_until = _NOW + 3600
    state.launch_wait_engines = ["claude"]
    state.launch_wait_candidates = []
    world = _World()
    world.state = state
    node = _Node(state, world, ())
    visited = set()
    candidate_events = {"なし", "他エンジンの候補が復帰"}
    for first in sorted(_events(world).keys() & candidate_events):
        for child, _outcome, _choices in explorer._branches(node, supervisor_payg.CHECK_SECONDS, first):
            explorer._judge(child)
            for second in sorted(_events(child.world).keys() & candidate_events):
                for outcome, _status, choices in explorer._branches(child, supervisor_payg.CHECK_SECONDS, second):
                    explorer._judge(outcome)
                    if "他エンジンの候補が復帰" in (first, second):
                        visited.update(label.split()[0] for label, _, _ in choices.taken)
    assert not explorer.violations, _report(explorer)
    assert "start" in visited


def _explore(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bounds: tuple[int, int], payg: bool) -> _Explorer:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    monkeypatch.setattr(supervisor_limits, "observed_reset", lambda _engine, now: now + _LIMIT_RELEASE if payg else None)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    _mutate(monkeypatch)
    _AUDIT_PAYG_SUBMISSIONS.clear()
    started = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        explorer = _Explorer(directory)

        _mock_stage_candidates(explorer, monkeypatch)
        states = explorer.explore(*bounds)
    seconds = time.monotonic() - started
    print(
        f"点検{bounds[0]}回・出来事と失敗{bounds[1]}個、従量課金{payg}: 状態{states}、点検{explorer.steps}回、{seconds:.1f}秒"
    )
    print("  " + ", ".join(f"{key} {count}" for key, count in sorted(explorer.outcomes.items())))
    print("  監査役の起動の送信: " + ", ".join(f"{key} {count}" for key, count in sorted(_AUDIT_PAYG_SUBMISSIONS.items())))
    return explorer


def _report(explorer: _Explorer) -> str:
    return "\n".join(f"{name}\n  " + "\n  ".join(trace) for name, trace in sorted(explorer.violations.items()))


@pytest.mark.parametrize("payg", [False, True])
@pytest.mark.parametrize(
    "bounds",
    [
        pytest.param((2, 2), id="short", marks=pytest.mark.cpu_limit(5.0, reason="点検2回までの組を列挙する")),
        *(
            pytest.param(
                bounds,
                id=name,
                marks=[
                    pytest.mark.skipif(
                        not _ALL,
                        reason="重い検査のため通常の試験から外す。"
                        "実行方法は.claude/skills/process-loop-supervisor-interleavings/SKILL.md",
                    ),
                    *HEAVY_SCENARIO_MARKS,
                ],
            )
            for name, bounds in (("wide", (3, 3)), ("deep", (4, 2)))
        ),
    ],
)
def test_every_sequence_keeps_the_supervisor_alive_and_stoppable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bounds: tuple[int, int], payg: bool
) -> None:
    explorer = _explore(tmp_path / "supervisor", monkeypatch, bounds, payg)
    assert explorer.outcomes and not explorer.violations, _report(explorer)


@pytest.mark.parametrize("failure", [sv.SEND_FAILED, "timed_out"])
@pytest.mark.parametrize("duration", [899, 900])
@pytest.mark.parametrize("payg", [False, True])
@pytest.mark.parametrize("intermediate", [False, True])
def test_wake_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str, duration: int, payg: bool, intermediate: bool
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    explorer = _Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT == "wake-timeout-ignored":
        _mutate(monkeypatch)
    world = _World()
    node = _Node(explorer.supervisor.state, world, ())
    explorer._step(node)
    original = node.state.orchestrator
    assert original
    world.sessions[original].status = "completed"
    world.end("worker", "failed")
    pick = world._pick
    attempted = []

    def fail_wake(name, *opts):
        if name == "wake":
            attempted.append(world.now)
            return failure
        return pick(name, *opts)

    monkeypatch.setattr(world, "_pick", fail_wake)
    start = world.now
    explorer._step(node)
    if intermediate:
        world.now = start + 30
        explorer._step(node)
        assert attempted == ([start, start + 30] if failure == sv.SEND_FAILED else [start])
    world.now = start + duration
    explorer._step(node)
    changed = node.state.orchestrator != original or node.state.pending_handoff is not None
    assert changed == (duration == 900), "性質14: 起こしの失敗が期限で交代に至らない"
    monkeypatch.setattr(world, "_pick", pick)
    for _ in range(4):
        if "worker" in world.delivered:
            break
        world.now += 30
        explorer._step(node)
    assert "worker" in world.delivered
    assert all(count == 1 for count in world.wake_deliveries.values())
    assert not world.missing_predecessor_note
    explorer._probe_recovery(node)
    assert not explorer.violations, _report(explorer)


@pytest.mark.parametrize("status", ["running", "success", "failed"])
@pytest.mark.parametrize("age", [0, 3599, 3600])
@pytest.mark.parametrize("covered", [True, False])
def test_remote_audit_retry(tmp_path, monkeypatch, status, age, covered):
    if _MUTANT == "remote-audit-ignored":
        _mutate(monkeypatch)
    world = _World()
    supervisor = _Supervisor(tmp_path / "supervisor", world)
    places = [supervisor_audit.local_key()] if covered else []
    remote = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": age, "status": status, "places": places}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [remote])
    deferred = covered and status != "failed" and age < 3600
    assert supervisor._plan_audit(_NOW) is not deferred, "別の場所の監査を見落とした"
    monkeypatch.setattr(world, "audit_remotes", lambda: [])
    delay = min(600, 3600 - age) if deferred else 0
    if delay:
        assert not supervisor._plan_audit(_NOW + delay - 1)
    assert supervisor._plan_audit(_NOW + delay)

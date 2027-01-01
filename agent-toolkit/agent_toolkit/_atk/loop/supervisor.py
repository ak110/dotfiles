"""スーパーバイザーの本体。

常駐のオーケストレーター（agents_server上のLLMのセッション）を起こし、交代させ、生かしておく。

スーパーバイザーは判断をしない。担当のターン終了・ユーザーの伝言・時刻の契機・判断の要る定期の仕事をオーケストレーターのターンの区切りで1通にまとめて送り
（結果の保留中はすぐに、モデルのターンが続く間は最古の項目が`DELIVERY_DEADLINE_SECONDS`を超えた時か、
定期の仕事が単独で起こす期限（`periodic.due_jobs`）を過ぎたときに送る）、
オーケストレーターが止まったか交代を求めたときに後任を起動するだけである（設計は`docs/development/design-process-loop.md`）。
スーパーバイザーの記録（`state.json`）は配送の読み位置とオーケストレーターの会話IDだけで、
レーンとWIの状態は持たない（正はレーンの登録・WIの所有・Git）。
起こしは項目を記録してから担当のDBへ1行だけ足し、担当へ渡ったと行が示した時に消し込む。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import subprocess
import sys
import traceback
from collections.abc import Callable

from agent_toolkit._atk import candidate_exclusions
from agent_toolkit._atk.loop import supervisor_budget, supervisor_limits, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop.failure_kinds import INFO, KINDS, LAUNCH, LAUNCH_QUERY, LAUNCH_RETIRE, LAUNCH_WITHDRAW, STEP, STOPS
from agent_toolkit._atk.loop.supervisor_commands import Commands
from agent_toolkit._atk.loop.supervisor_drain import Drains
from agent_toolkit._atk.loop.supervisor_handoff import (
    BOOT_PROMPT,
    DISTRIBUTION_LIMIT_SECONDS,
    DISTRIBUTION_MIN_AGE_SECONDS,
    DISTRIBUTION_QUIET_SECONDS,
    FAILURE_LIMIT,
    LABEL,
    USAGE_LIMIT_WAIT_SECONDS,
    WORK_DIRECTORY,
)
from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import (
    DELIVERY_DEADLINE_SECONDS,
    FAILURE_PAUSE_SECONDS,
    FAILURE_WINDOW_SECONDS,
    HANDOFF_DISTRIBUTION,
    HANDOFF_REQUEST,
    HANDOFF_STALL_SECONDS,
    HANDOFF_USAGE,
    LANE_REASON_HEADING,
    LAUNCH_TIMEOUT_SECONDS,
    UNDELIVERED_LIMIT,
    Operations,
    Outcome,
    SessionInfo,
    load,
)
from agent_toolkit._atk.loop_state import drain, state_file
from agent_toolkit._common import claude_usage_limit, context_policy, process_tree, quota_failure
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.stop_reasons import PAYG, SUBSCRIPTION, ConnectionStop

__all__ = [
    "BOOT_PROMPT",
    "DELIVERY_DEADLINE_SECONDS",
    "DISTRIBUTION_LIMIT_SECONDS",
    "DISTRIBUTION_MIN_AGE_SECONDS",
    "DISTRIBUTION_QUIET_SECONDS",
    "FAILURE_LIMIT",
    "FAILURE_PAUSE_SECONDS",
    "FAILURE_WINDOW_SECONDS",
    "INFO",
    "LANE_REASON_HEADING",
    "LABEL",
    "LAUNCH",
    "LAUNCH_QUERY",
    "LAUNCH_TIMEOUT_SECONDS",
    "STEP",
    "STOPS",
    "UNREACHABLE",
    "USAGE_LIMIT_HANDOFF_SECONDS",
    "USAGE_LIMIT_RESUME_GRACE_SECONDS",
    "USAGE_LIMIT_WAIT_SECONDS",
    "WORK_DIRECTORY",
    "Supervisor",
]

USAGE_LIMIT_HANDOFF_SECONDS = 900
USAGE_LIMIT_RESUME_GRACE_SECONDS = 600
UNREACHABLE = "unreachable"


_REFUSED = "伝言を続けて渡せない"


def _retry_at(now: float, quota: quota_failure.Failure) -> float:
    """回復を観測できない種類のClaudeの枠は、リセット権で早く戻っても分からない。
    解除予定まで待たず、起動を断られた時と同じ間隔で試し直す。 pyfltr: allow-comment(判断の理由)
    """
    until = quota.retry_at(now, USAGE_LIMIT_WAIT_SECONDS)
    unobservable = quota.engine == "claude" and quota.limit_type not in {None, *claude_usage_limit.REPORT_WINDOWS}
    return min(until, now + USAGE_LIMIT_WAIT_SECONDS) if unobservable else until


def _recorded(stop: ConnectionStop) -> float:
    return stop.recorded_at


def _reason(quota: quota_failure.Failure) -> str:
    return quota.kind if quota.limit_type is None else f"{quota.kind}:{quota.limit_type}"


class Supervisor(Commands, Drains):
    def __init__(
        self,
        directory: pathlib.Path,
        ops: Operations,
        *,
        box: pathlib.Path | None = None,
    ) -> None:
        self.directory = directory
        self.ops = ops
        self.box = box
        self._box_polled_at = None
        self.waiting = self._unknown = False
        self._hold_until = 0.0
        self._refused_engines = set()
        self._budget_checked_at = float("-inf")
        self._recovery_checked_at = float("-inf")
        self._codex_checked_at = float("-inf")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / WORK_DIRECTORY).mkdir(exist_ok=True)
        self.state = load(directory)
        (directory / "contract.md").unlink(missing_ok=True)
        if self.state.periodic_origin is None and self.state.orchestrators:
            self.state.periodic_origin = float(self.state.orchestrators[0].get("started_at") or 0) or None
        # 状態を読み書きできない間に前のプロセスが作ったUWIは、状態に残らない。ここを通れば直っているため、番号から閉じる。
        # pyfltr: allow-comment(判断の理由)
        self._close_outage(self._outage_proposal(), None)
        self._save()
        self._swept_at = None
        self._reload = False

    @property
    def supervisor_id(self) -> str:
        return self.state.supervisor_id

    def _save(self) -> None:
        atomic_write(self.directory / state_file.NAME, json.dumps(dataclasses.asdict(self.state), ensure_ascii=False))
        self._unsaved = False

    def add_note(self, ident: str, text: str) -> None:
        self.state.pending.append({"id": ident, "note": text})
        self._save()

    def step(self, now: float, distribution: str) -> Outcome:
        if self._reload and not self._reload_state(now):
            return "stop" if self._take_stop() else "continue"
        try:
            outcome = self._step(now, distribution)
            if outcome != "stop":
                self._check_budget_wait(now)
            self._outage_ended()
            self._reconcile_failure_questions(now)
            proposal = self._failure_ended(STEP)
            self._save_unsaved()
            if proposal:
                self._close_recovered_failure(proposal)
        except Exception as error:  # noqa: BLE001  # 常駐を終えないため
            print(redact_secrets(traceback.format_exc()), end="", file=sys.stderr, flush=True)
            print(f"ERROR process-loop: 点検が例外で終わった: {type(error).__name__}: {redact_secrets(str(error))}", flush=True)
            if not self._reload_state(now):
                return "stop" if self._take_stop() else "continue"
            try:
                self._failure_continues(now, STEP, type(error).__name__, str(error))
                self._outage_ended()
            except OSError as unsaved:
                print(f"ERROR process-loop: 点検の失敗を保存できない: {redact_secrets(str(unsaved))}", flush=True)
                self._outage_continues(now, unsaved)
            return "stop" if self._take_stop() else "continue"
        return outcome

    def _reload_state(self, now: float) -> bool:
        try:
            self.state = load(self.directory)
        except OSError as error:
            self._reload = True
            print(
                f"WARNING process-loop: スーパーバイザーの状態を読めない。次の点検で読み直す: {error}",
                file=sys.stderr,
                flush=True,
            )
            self._outage_continues(now, error)
            return False
        self._reload = self._unsaved = False
        return True

    def _check_budget_wait(self, now: float) -> None:
        st = self.state
        seen = self._orchestrator_seen
        info = seen[1] if seen and seen[0] == st.orchestrator else None
        quota = info.quota if info is not None else None
        if self._unknown:
            return
        if self.waiting:
            stops = self.ops.connection_stops(now)
            other = any(stop.waits and (stop.engine, stop.connection) != ("claude", SUBSCRIPTION) for stop in stops)
            rejected = other or "claude" in supervisor_payg.engine_stops(stops, PAYG)
            waiting = "claude" in self._refused_engines and not rejected
        elif info is not None and info.status == UNREACHABLE:
            return
        else:
            waiting = (
                info is not None
                and info.status == "running"
                and st.pending_handoff is None
                and quota is not None
                and quota.engine == "claude"
                and "payg" not in quota.connections
                and quota.kind == quota_failure.USAGE_LIMIT
            )
        if waiting:
            if now - self._budget_checked_at < supervisor_payg.CHECK_SECONDS:
                return
            self._budget_checked_at = now
        else:
            self._budget_checked_at = float("-inf")
        supervisor_budget.reconcile(st, self.ops, self._save, now, waiting=waiting)

    def retries_at_check_interval(self) -> bool:
        return any(key in self.state.failure_streaks for key in (LAUNCH_QUERY, LAUNCH_WITHDRAW, LAUNCH_RETIRE, STEP))

    def _take_stop(self) -> bool:
        path = self.directory / "stop.json"
        if not path.exists():
            return False
        drain.clear(self.directory)
        path.unlink(missing_ok=True)
        return True

    def _stop_waiting_orchestrator(self) -> bool:
        orchestrator = self.state.orchestrator
        if orchestrator is None or not (self.directory / "stop.json").exists():
            return False
        self._record_handoff("停止の求め", self._handoff_note())
        self.ops.stop(orchestrator)
        return self._take_stop()

    def _without_turn(self) -> bool:
        st = self.state
        return st.orchestrator is None or st.failure_pause_until is not None or st.pending_handoff is not None

    def _step(self, now: float, distribution: str) -> Outcome:
        st = self.state
        self._orchestrator_seen = None
        self.waiting = self._unknown = False
        self._observe_drain(now)
        self._settle_wakes(now)
        self._ingest(now)
        self._housekeep(now)
        self._retire_legacy_launches(now)
        self._observe_distribution(now, distribution)
        self._advance_commands(now)
        self._audit(now)
        self._check_drain(now)
        self._stamp_pending(now)
        if self._without_turn() and (self._take_stop() or self._drained(now, reachable=False)):
            return "stop"
        self._release_recovered_claude(now, "claude" in self._refused_engines)
        self._refresh_codex(now, "codex" in self._refused_engines)
        if st.failure_pause_until is not None and (paused := self._await_failure_pause(now)) is not None:
            return paused
        if (
            st.pending_handoff is not None
            and st.pending_handoff.get("kind") == HANDOFF_USAGE
            and (resumed := self._cancel_usage_handoff(now)) is not None
        ):
            return resumed
        if st.pending_handoff is not None:
            return self._continue_handoff(now, distribution)
        if st.orchestrator is None:
            return self._start(now, distribution)
        info = self._orchestrator_info()
        if info.status == UNREACHABLE:
            repeated = INFO in st.failure_streaks
            self._failure_continues(now, INFO, info.error or UNREACHABLE)
            return "stop" if repeated and self._take_stop() else "continue"
        self._failure_ended(INFO)
        if info.status in supervisor_records.ACTIVE_STATUSES:
            exhausted = info.quota is not None and info.quota.kind == quota_failure.USAGE_LIMIT
            if (info.result_held or exhausted) and self._stop_waiting_orchestrator():
                return "stop"
            if exhausted and self._drained(now, reachable=False):
                return "stop"
            for attempt in st.wake_attempts.values():
                attempt["idle_since"] = None
            if info.status == "running" and (handoff := self._usage_wait_handoff(now, distribution, info)) is not None:
                return handoff
            if (self.directory / "stop.json").exists():
                return "continue"
            if (
                info.status == "running"
                and (st.undelivered < UNDELIVERED_LIMIT or now - (st.undelivered_at or 0.0) >= DELIVERY_DEADLINE_SECONDS)
                and (info.result_held or self._overdue(now) or any(item.standalone for item in self._due_jobs(now)))
                and (not self._handoff_requested() or self._stalled_handoff(now, info) is not None)
            ):
                return self._wake(now, info)
            return "continue"
        if st.wake_attempts and self._stop_waiting_orchestrator():
            return "stop"
        if self._take_stop() or self._drained(now, reachable=info.status in ("completed", None)):
            return "stop"
        if st.wake_attempts:
            # 渡れば次のターンが始まるため、前のターンの終わり方では交代を決めない。 pyfltr: allow-comment(判断の理由)
            if not self._wake_expired(now):
                return "continue"
            return self._begin_handoff(now, distribution, "伝言を期限までに受け取らない", failure=True, info=info)
        if st.undelivered >= UNDELIVERED_LIMIT:
            return self._begin_handoff(now, distribution, _REFUSED, failure=True, info=info)
        # 照会は登録簿しか読めないので、ターンの区切りとして扱い、起こしの送信の結果で交代を決める。
        # pyfltr: allow-comment(判断の理由)
        if info.status not in ("completed", None):
            info = self._judged(now, info)
            if info.quota is not None:
                return self._quota_failed(now, distribution, info, info.quota)
            reason = f"オーケストレーターが止まった（状態: {info.status or '不明'}）"
            if info.error:
                reason += f"。エラー: {info.error}"
            return self._begin_handoff(now, distribution, reason, failure=True, info=info)
        if info.status == "completed":
            self._forget_declined_starts()
        if (suspended := st.handoff_suspended) is not None and self._handoff_retry_due(now):
            return self._begin_handoff(now, distribution, suspended["reason"], kind=suspended.get("kind", ""))
        if (request := self._read_request("handoff.json")) is not None:
            if self._requested_now(request):
                outcome = self._begin_handoff(now, distribution, "オーケストレーターの求め", kind=HANDOFF_REQUEST)
                (self.directory / "handoff.json").unlink(missing_ok=True)
                return outcome
            (self.directory / "handoff.json").unlink(missing_ok=True)
        if st.handoff_suspended is None and self._distribution_settled(now):
            return self._begin_handoff(now, distribution, "配布物の更新", kind=HANDOFF_DISTRIBUTION)
        if info.tokens is not None and info.tokens >= context_policy.rotation_ceiling(info.window, info.engine):
            return self._begin_handoff(now, distribution, f"コンテキスト使用量{int(info.tokens)}が上限を超えた")
        outcome = self._wake(now, info)
        if st.undelivered >= UNDELIVERED_LIMIT:
            return self._begin_handoff(now, distribution, _REFUSED, failure=True, info=info)
        return outcome

    def _judged(self, now: float, info: SessionInfo) -> SessionInfo:
        st = self.state
        assert st.orchestrator is not None
        if info.quota is None and st.orchestrator not in st.quota_seen:
            self._ingest(now)
        seen = st.quota_seen.pop(st.orchestrator, None)
        quota = info.quota or quota_failure.from_public(seen)
        if quota is not None and quota.engine is None and info.engine is not None:
            quota = dataclasses.replace(quota, engine=info.engine)
        authentication_failed = info.authentication_failed or quota_failure.is_authentication(seen)
        return dataclasses.replace(info, quota=quota, authentication_failed=authentication_failed)

    def _quota_failed(self, now: float, distribution: str, info: SessionInfo, quota: quota_failure.Failure) -> Outcome:
        until = _retry_at(now, quota)
        label = "利用上限" if quota.kind == quota_failure.USAGE_LIMIT else "残高不足"
        if info.connection == "credits" and not quota.connections:
            # サブスクリプションは断られていないため外さない。クレジットでの失敗が続く時は、停止の回数で休ませる。
            # pyfltr: allow-comment(判断の理由)
            reason = f"オーケストレーターがクレジットを使い切った（{quota.engine}）"
            print(f"{reason}。後任を起動する", flush=True)
            return self._begin_handoff(now, distribution, reason, failure=True, info=info)
        if quota.engine in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES:
            print(f"オーケストレーターが{label}で止まった（{quota.engine}の一部のモデル）。後任を起動する", flush=True)
            return self._begin_handoff(
                now, distribution, f"オーケストレーターが{label}で止まった（{quota.engine}）", limited=True
            )
        if quota.waits or quota.engine is None:
            connection = supervisor_payg.failed_connections(quota)[-1]
            self._record_stop(now, ConnectionStop(quota.engine or "", connection, _reason(quota), until, now, waits=True))
            print(f"オーケストレーターが{label}で止まった。{clock(until)}まで待ってから後任を起動する", flush=True)
            return self._begin_handoff(now, distribution, "利用上限の解除を待った後の再開", limited=True)
        self._reject(now, quota.engine, quota, until)
        usable = supervisor_payg.usable(self.ops.connection_stops(now))
        kept = "従量課金の接続だけを残して" if quota.engine in usable else "外して"
        print(
            f"オーケストレーターが{label}で止まった（{quota.engine}）。{clock(until)}まで{quota.engine}を{kept}後任を起動する",
            flush=True,
        )
        return self._begin_handoff(now, distribution, f"オーケストレーターが{label}で止まった（{quota.engine}）", limited=True)

    def _usage_wait_handoff(self, now: float, distribution: str, info: SessionInfo) -> Outcome | None:
        """2026-12-13、Claudeの週次上限でCodexを使えるのにprocess-loopが84分止まった。 pyfltr: allow-comment(判断の理由)"""
        quota = info.quota
        if quota is None or quota.kind != quota_failure.USAGE_LIMIT:
            self.state.usage_wait_seen = None
            if self.state.handoff_suspended is None:
                self._refused_engines = set()
            return None
        resets = quota.resets()
        engine = quota.engine
        if (
            engine is not None
            and engine not in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES
            and (resets is None or resets - now >= USAGE_LIMIT_HANDOFF_SECONDS)
        ):
            self._note_usage_wait(now, engine, quota)
            if not self._can_launch(now):
                # 会話を替えると、解除で再開する会話も失うため、使える候補が戻るまで前任の再開を待つ。
                # pyfltr: allow-comment(判断の理由)
                supervisor_records.record_exhaustion(self.state, now, [f"{engine}: 利用上限"])
                self._save()
                return None
            return self._begin_handoff(
                now, distribution, f"利用上限の解除まで15分以上または予定不明（{engine}）", kind=HANDOFF_USAGE
            )
        if resets is None or now < resets + USAGE_LIMIT_RESUME_GRACE_SECONDS:
            return None
        print(f"オーケストレーターが利用上限の解除予定（{clock(resets)}）を過ぎても再開しない。後任を起動する", flush=True)
        return self._begin_handoff(now, distribution, "利用上限の解除予定を過ぎても再開しない", kind=HANDOFF_USAGE)

    def _note_usage_wait(self, now: float, engine: str, quota: quota_failure.Failure) -> None:
        """会話を残して待つ間は、同じ拒否が点検のたびに見える。
        そのたびに記録すると、回復を確かめる起点と試し直す期限が先へ進み続け、どちらも始まらない。
        pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        seen = [st.generation, engine, quota.limit_type, quota.resets_at]
        if seen == st.usage_wait_seen:
            return
        st.usage_wait_seen = seen
        self._reject(now, engine, quota, _retry_at(now, quota))

    def _reject(self, now: float, engine: str, quota: quota_failure.Failure, until: float) -> None:
        for connection in supervisor_payg.failed_connections(quota):
            self._record_stop(now, ConnectionStop(engine, connection, _reason(quota), until, now))

    def _cancel_usage_handoff(self, now: float) -> Outcome | None:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        info = self._orchestrator_info()
        if info.status != "running" or info.quota is not None:
            return None
        withdrawn = self._withdraw_launch(now, f"orchestrator:{st.launch_attempt}", "前任が利用上限の解除で再開した")
        if not withdrawn:
            return "continue" if withdrawn is None else None
        self._advance_launch()
        self._failure_ended(LAUNCH)
        st.launch_payg = None
        if info.engine is not None:
            self.ops.clear_connections(info.engine, (SUBSCRIPTION,), now)
        st.pending_handoff = st.launch_wait_engines = None
        self._refused_engines = set()
        self._save()
        print(f"前任 {pending['predecessor']} が利用上限の解除で再開した。交代を取り消し、前任へ配送を戻す", flush=True)
        return "continue"

    def _release_recovered_claude(self, now: float, refused: bool) -> None:
        """ユーザーがリセット権を使うと、解除予定の時刻は変わらずに枠だけが戻る。
        期限だけを見ると、枠が残るのに週の解除までprocess-loopが止まる。 pyfltr: allow-comment(判断の理由)
        """
        stops = [stop for stop in self.ops.connection_stops(now) if stop.engine == "claude"]
        rejection = max((stop for stop in stops if stop.waits or stop.connection == SUBSCRIPTION), default=None, key=_recorded)
        if rejection is None and not refused:
            return
        since = now if rejection is None else rejection.recorded_at
        checked = self._recovery_checked_at if rejection is None else max(since, self._recovery_checked_at)
        if now - checked < supervisor_payg.CHECK_SECONDS:
            return
        self._recovery_checked_at = now
        limit_type = None if rejection is None else rejection.limit_type
        if not self.ops.claude_recovered(limit_type, since) or rejection is None:
            return
        self.ops.clear_connections("claude", (SUBSCRIPTION, PAYG), now)
        print("Claudeの利用枠が解除予定より前に回復した。除外と起動の待ちを終える", flush=True)

    def _refresh_codex(self, now: float, refused: bool) -> None:
        if refused and now - self._codex_checked_at >= supervisor_payg.CHECK_SECONDS:
            self._codex_checked_at = now
            self.ops.refresh_codex()

    def _handoff_requested(self) -> bool:
        request = self._read_request("handoff.json")
        return self._requested_now(request)

    def _stalled_handoff(self, now: float, info: SessionInfo) -> float | None:
        request = self._read_request("handoff.json") if info.result_held else None
        if not self._requested_now(request):
            return None
        at = request.get("at")
        return at if isinstance(at, (int, float)) and now - at >= HANDOFF_STALL_SECONDS else None

    def _handoff_retry_due(self, now: float) -> bool:
        st = self.state
        if st.handoff_retry_at is not None and now < st.handoff_retry_at:
            return False
        return self._can_launch(now)

    def _can_launch(self, now: float) -> bool:
        return self._allowed(now, self._admissions(now))

    def _await_failure_pause(self, now: float) -> Outcome | None:
        st = self.state
        assert st.failure_pause_until is not None
        if now < st.failure_pause_until:
            return "continue"
        self.end_failure_pause("休止の時間が過ぎた")
        return None

    def end_failure_pause(self, why: str) -> None:
        st = self.state
        paused = st.failure_pause_until is not None
        st.failure_pause_until = st.failure_pause_cause = None
        self._save()
        (self.directory / "stopped.json").unlink(missing_ok=True)
        if paused:
            print(f"停止の上限による休止を終え、オーケストレーターの起動を再び試す（{why}）", flush=True)

    def _query_launch(
        self, now: float, key: str, arguments: supervisor_records.OrchestratorArguments, replaces: str | None
    ) -> supervisor_records.Launch | None:
        return self._launch_operation(now, key, lambda: self.ops.start(key, arguments, replaces))

    def _withdraw_launch(self, now: float, key: str, reason: str) -> bool | None:
        return self._launch_operation(now, key, lambda: self.ops.withdraw(key, reason), LAUNCH_WITHDRAW)

    def _launch_operation[T](self, now: float, key: str, operation: Callable[[], T], streak: str = LAUNCH_QUERY) -> T | None:
        try:
            result = operation()
        except (OSError, ValueError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
            print(
                f"WARNING process-loop: {KINDS[streak].label}（{key}）ができない: {redact_secrets(str(error))}。次の点検でやり直す",
                flush=True,
            )
            self._failure_continues(now, streak, type(error).__name__, str(error))
            return None
        self._failure_ended(streak)
        return result

    def _retire_legacy_launches(self, now: float) -> None:
        st = self.state
        for key in list(st.legacy_launches):
            if self._launch_operation(now, key, lambda key=key: self.ops.retire(key) or True, LAUNCH_RETIRE) is None:
                return
            st.legacy_launches.remove(key)
            self._save()

    def _record_failure(self, now: float, info: SessionInfo | None = None) -> bool:
        st = self.state
        supervisor_payg.record_stop(st, now, info)
        supervisor_limits.record_stop(st, now, info)
        st.auth_stops = [stop for stop in st.auth_stops if now - stop[0] < FAILURE_WINDOW_SECONDS]
        if info is not None and info.authentication_failed:
            st.auth_stops.append([now, info.engine or ""])
        st.failures = [at for at in st.failures if now - at < FAILURE_WINDOW_SECONDS] + [now]
        self._unsaved = True
        return len(st.failures) >= FAILURE_LIMIT

    def _failed(self, now: float, detail: str, cause: str | None = None) -> Outcome:
        st = self.state
        st.failures, st.payg_stops, st.limit_stops, st.auth_stops = [], [], [], []
        st.failure_pause_until, st.failure_pause_cause = now + FAILURE_PAUSE_SECONDS, cause
        detail += f"。原因: {cause}" if cause is not None else ""
        self._save()
        atomic_write(
            self.directory / "stopped.json",
            json.dumps({"at": now, "detail": detail, "resume_at": st.failure_pause_until}, ensure_ascii=False),
        )
        print(
            "ERROR process-loop: "
            f"{detail}。{clock(st.failure_pause_until)}までオーケストレーターの起動を休み、その後に再び試す",
            flush=True,
        )
        return "continue"

    def orchestrator_sessions(self) -> set[str]:
        return {str(record["session_id"]) for record in self.state.orchestrators}

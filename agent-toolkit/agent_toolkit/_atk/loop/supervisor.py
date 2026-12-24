"""スーパーバイザーの本体。  pyfltr: allow-comment

常駐のオーケストレーター（agents_server上のLLMのセッション）を起こし、交代させ、生かしておく。

スーパーバイザーは判断をしない。担当のturn終了・ユーザーの伝言・時刻の契機・判断の要る定期の仕事をオーケストレーターのturnの区切りで1通にまとめて送り
（結果の保留中はすぐに、モデルのturnが続く間は最古の項目が`DELIVERY_DEADLINE_SECONDS`を超えた時か、
定期の仕事が単独で起こす期限（`periodic.due_jobs`）を過ぎたときに送る）、
オーケストレーターが止まったか交代を求めたときに後任を起動するだけである（設計は`docs/development/design-process-loop.md`）。
スーパーバイザーの記録（`state.json`）は配送の読み位置とオーケストレーターの会話IDだけで、
レーンとWIの状態は持たない（正はレーンの登録・WIのリース・Git）。
起こしは項目を記録してから担当のDBへ1行だけ足し、担当へ渡ったと行が示した時に消し込む。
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
from agent_toolkit._atk.loop.supervisor_commands import Commands
from agent_toolkit._atk.loop.supervisor_drain import Drains
from agent_toolkit._atk.loop.supervisor_handoff import (
    BOOT_PROMPT,
    CONTRACT,
    DISTRIBUTION_LIMIT_SECONDS,
    DISTRIBUTION_MIN_AGE_SECONDS,
    DISTRIBUTION_QUIET_SECONDS,
    FAILURE_LIMIT,
    LABEL,
    LAUNCH,
    LAUNCH_LABEL,
    STOPS,
    STOPS_LABEL,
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
    KEPT_HEADING,
    LANE_REASON_HEADING,
    LAUNCH_TIMEOUT_SECONDS,
    UNDELIVERED_LIMIT,
    Operations,
    Outcome,
    SessionInfo,
    load,
)
from agent_toolkit._atk.loop_state import drain, state_file
from agent_toolkit._atk.loop_state.service import LOGS_COMMAND
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import claude_usage_limit, context_policy, quota_failure
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets

__all__ = [
    "BOOT_PROMPT",
    "CONTRACT",
    "DELIVERY_DEADLINE_SECONDS",
    "DISTRIBUTION_LIMIT_SECONDS",
    "DISTRIBUTION_MIN_AGE_SECONDS",
    "DISTRIBUTION_QUIET_SECONDS",
    "FAILURE_LIMIT",
    "FAILURE_PAUSE_SECONDS",
    "FAILURE_WINDOW_SECONDS",
    "INFO",
    "INFO_LABEL",
    "KEPT_HEADING",
    "LANE_REASON_HEADING",
    "LABEL",
    "LAUNCH",
    "LAUNCH_LABEL",
    "LAUNCH_QUERY",
    "LAUNCH_QUERY_LABEL",
    "LAUNCH_TIMEOUT_SECONDS",
    "STEP",
    "STEP_LABEL",
    "STOPS",
    "STOPS_LABEL",
    "UNREACHABLE",
    "USAGE_LIMIT_HANDOFF_SECONDS",
    "USAGE_LIMIT_RESUME_GRACE_SECONDS",
    "USAGE_LIMIT_WAIT_SECONDS",
    "WORK_DIRECTORY",
    "Supervisor",
    "process_loop_release",
]

USAGE_LIMIT_HANDOFF_SECONDS = 900
"""解除待ちがこの長さ以上なら、同じ会話の再開を待たずに後任を起動する。  pyfltr: allow-comment"""
USAGE_LIMIT_RESUME_GRACE_SECONDS = 600
"""`running`のまま利用上限の解除を待つオーケストレーターを、解除予定からこの時間を過ぎても再開しなければ後任へ替える。

agents_serverは解除の直後に会話を再開するため、その再開と重ならない時間を置く。  pyfltr: allow-comment
"""
LAUNCH_QUERY = "launch_query"
"""起動の成否を照会できない失敗。成否が分からないため試行番号を進めず、次の点検で同じ起動を照会する。  pyfltr: allow-comment"""
LAUNCH_QUERY_LABEL = "オーケストレーターの起動照会"
INFO = "info"
INFO_LABEL = "オーケストレーターの状態の照会"
STEP = "step"
STEP_LABEL = "スーパーバイザーの点検"
UNREACHABLE = "unreachable"
"""agents_serverへ照会できなかった。オーケストレーターが止まったとは見なさず、次の点検で確かめ直す。  pyfltr: allow-comment"""


_REFUSED = "伝言を続けて渡せない"


def _retry_at(now: float, quota: quota_failure.Failure) -> float:
    """止まったengineを外すか、解除を待つ期限を返す。  pyfltr: allow-comment

    回復を観測できない種類のClaudeの枠は、リセット権で早く戻っても分からない。
    解除予定まで待たず、起動を断られた時と同じ間隔で試し直す。
    """
    until = quota.retry_at(now, USAGE_LIMIT_WAIT_SECONDS)
    unobservable = quota.engine == "claude" and quota.limit_type not in {None, *claude_usage_limit.REPORT_WINDOWS}
    return min(until, now + USAGE_LIMIT_WAIT_SECONDS) if unobservable else until


class Supervisor(Commands, Drains):
    def __init__(
        self,
        directory: pathlib.Path,
        ops: Operations,
        *,
        box: pathlib.Path | None = None,
    ) -> None:
        """`directory`は`<状態ディレクトリ>/process-loop/supervisor`である。  pyfltr: allow-comment

        `box`は`tell`の伝言の共有の受付を持つprivate-notesで、Noneなら伝言を扱わない。
        """
        self.directory = directory
        self.ops = ops
        self.box = box
        self._box_polled_at = None
        self._payg_checked_at = float("-inf")
        self._recovery_checked_at = float("-inf")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / WORK_DIRECTORY).mkdir(exist_ok=True)
        self.state = load(directory)
        if self.state.periodic_origin is None and self.state.orchestrators:
            self.state.periodic_origin = float(self.state.orchestrators[0].get("started_at") or 0) or None
        self._save()
        self._swept_at = None
        self._reload = False

    @property
    def supervisor_id(self) -> str:
        return self.state.supervisor_id

    def _save(self) -> None:
        atomic_write(self.directory / state_file.NAME, json.dumps(dataclasses.asdict(self.state), ensure_ascii=False))

    def add_note(self, ident: str, text: str) -> None:
        """オーケストレーターの次の区切りに届ける知らせを足す。  pyfltr: allow-comment"""
        self.state.pending.append({"id": ident, "note": text})
        self._save()

    def step(self, now: float, distribution: str) -> Outcome:
        """1回の点検。想定外の例外でもプロセスを終えず、保存済みの状態へ戻して次の点検でやり直す。  pyfltr: allow-comment

        プロセスを起動し直した時と同じ復帰である（状態は`state.json`だけにあり、どの時点でも起動し直せる）。
        端末で動かすときは、終わったプロセスを起動し直す仕組みがない。
        状態を読めない間は、手元の途中の状態で上書きしないよう何も保存せず、次の点検で読み直す。
        """
        if self._reload and not self._reload_state():
            return "stop" if self._take_stop() else "continue"
        try:
            outcome = self._step(now, distribution)
            self._track_claude_wait(now)
            self._failure_ended(STEP)
            if outcome != "stop":
                self._check_budget_wait(now)
            self._reconcile_failure_questions(now)
        except Exception as error:  # noqa: BLE001  # 常駐を終えないため
            print(redact_secrets(traceback.format_exc()), end="", file=sys.stderr, flush=True)
            print(f"ERROR process-loop: 点検が例外で終わった: {type(error).__name__}: {redact_secrets(str(error))}", flush=True)
            if not self._reload_state():
                return "stop" if self._take_stop() else "continue"
            self._failure_continues(
                now,
                STEP,
                STEP_LABEL,
                type(error).__name__,
                str(error),
                hint=f"{LOGS_COMMAND}（前景起動では起動元の端末）で例外の内容を確かめる",
            )
            return "stop" if self._take_stop() else "continue"
        return outcome

    def _reload_state(self) -> bool:
        """保存済みの状態へ戻す。読めなければFalseを返し、次の点検でやり直す。  pyfltr: allow-comment"""
        try:
            self.state = load(self.directory)
        except OSError as error:
            self._reload = True
            print(
                f"WARNING process-loop: スーパーバイザーの状態を読めない。次の点検で読み直す: {error}",
                file=sys.stderr,
                flush=True,
            )
            return False
        self._reload = False
        return True

    def _check_budget_wait(self, now: float) -> None:
        st = self.state
        seen = self._orchestrator_seen
        info = seen[1] if seen and seen[0] == st.orchestrator else None
        quota = info.quota if info is not None else None
        if st.launch_wait_until is not None:
            waiting = (
                st.handoff_suspended is None and "claude" in st.rejected_engines and st.rejected_payg.get("claude", 0) <= now
            )
        elif st.usage_limit_until is not None:
            waiting = st.usage_wait_claude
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
        supervisor_budget.reconcile(st, self.ops, self._save, now, waiting=waiting, interval=supervisor_payg.CHECK_SECONDS)

    def retries_at_check_interval(self) -> bool:
        """照会か点検が失敗し続けている間は、起動の途中でも通常の点検の間隔で試し直す。  pyfltr: allow-comment"""
        return any(key in self.state.failure_streaks for key in (LAUNCH_QUERY, STEP))

    def _take_stop(self) -> bool:
        path = self.directory / "stop.json"
        if not path.exists():
            return False
        # 終了待ちの記録を残すと、次の起動がすぐに終わる。  # pyfltr: allow-comment
        drain.clear(self.directory)
        path.unlink(missing_ok=True)
        return True

    def _stop_waiting_orchestrator(self) -> bool:
        """停止を求められていれば、turnの途中で待つオーケストレーターを止めて真を返す。

        残すと、担当の終了か上限の解除で自分から再開し、スーパーバイザーのない間に新しい仕事を始める。
        交代として記録し、最後のturnで届いた伝言は次の起動の後任へ渡す。  pyfltr: allow-comment
        """
        orchestrator = self.state.orchestrator
        if orchestrator is None or not (self.directory / "stop.json").exists():
            return False
        self._record_handoff("停止の求め", self._handoff_note())
        self.ops.stop(orchestrator)
        return self._take_stop()

    def _without_turn(self) -> bool:
        """待つか起動する途中で、中断するモデルのturnがない。  pyfltr: allow-comment"""
        st = self.state
        waits = (st.failure_pause_until, st.launch_wait_until, st.usage_limit_until, st.pending_handoff)
        return st.orchestrator is None or any(value is not None for value in waits)

    def _step(self, now: float, distribution: str) -> Outcome:
        """点検の本体。  pyfltr: allow-comment

        担当の終了は毎回取り込み、交代はオーケストレーターのturnの区切りでだけ行う。
        送信はturnの区切りと結果の保留中に行い、モデルのturnが続く間は最古の項目が期限を超えた時か、
        定期の仕事が単独で起こす期限を過ぎたときだけ行う。
        停止要求には、モデルのturnが進んでいる間を除くどの状態でも従う。
        """
        st = self.state
        self._orchestrator_seen = None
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
        self._release_recovered_claude(now)
        if st.failure_pause_until is not None and (paused := self._await_failure_pause(now)) is not None:
            return paused
        if (
            st.pending_handoff is not None
            and st.pending_handoff.get("kind") == HANDOFF_USAGE
            and (resumed := self._cancel_usage_handoff(now)) is not None
        ):
            return resumed
        # 交代の途中でも、使える候補がなく待つ間は起動を試さない。  # pyfltr: allow-comment
        # 前任へ配送を戻した間（`handoff_suspended`）は、前任への配送を止めない。  # pyfltr: allow-comment
        if (
            st.launch_wait_until is not None
            and (st.pending_handoff is not None or st.orchestrator is None)
            and (waited := self._await_launch_wait(now)) is not None
        ):
            return waited
        if st.pending_handoff is not None:
            return self._continue_handoff(now, distribution)
        if st.orchestrator is None:
            return self._start(now, distribution)
        if st.usage_limit_until is not None:
            return self._await_usage_limit(now, distribution)
        info = self._orchestrator_info()
        if info.status == UNREACHABLE:
            # 1回の失敗は一時的でありうる。  # pyfltr: allow-comment
            # 続けて照会できないときは、turnの区切りが分からないため停止要求に従う。  # pyfltr: allow-comment
            repeated = INFO in st.failure_streaks
            self._failure_continues(now, INFO, INFO_LABEL, UNREACHABLE, show_reason=False)
            return "stop" if repeated and self._take_stop() else "continue"
        self._failure_ended(INFO)
        if info.status in supervisor_records.ACTIVE_STATUSES:
            # 結果の保留中と利用上限の解除を待つ間は、状態が`running`でもモデルのturnは進んでいない。  # pyfltr: allow-comment
            exhausted = info.quota is not None and info.quota.kind == quota_failure.USAGE_LIMIT
            if (info.result_held or exhausted) and self._stop_waiting_orchestrator():
                return "stop"
            if exhausted and self._drained(now, reachable=False):
                return "stop"
            for attempt in st.wake_attempts.values():
                attempt["idle_since"] = None
            if info.status == "running" and (handoff := self._usage_wait_handoff(now, distribution, info)) is not None:
                return handoff
            # 停止を求められた後の伝言はturnを延ばすため、次の起動まで残す。  # pyfltr: allow-comment
            if (self.directory / "stop.json").exists():
                return "continue"
            # 交代は保留中のバックグラウンドの処理も止めるので、turnの区切りまで待つ。  # pyfltr: allow-comment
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
            # 渡れば次のturnが始まるため、前のturnの終わり方では交代を決めない。  # pyfltr: allow-comment
            if not self._wake_expired(now):
                return "continue"
            return self._begin_handoff(now, distribution, "伝言を期限までに受け取らない", failure=True, info=info)
        if st.undelivered >= UNDELIVERED_LIMIT:
            return self._begin_handoff(now, distribution, _REFUSED, failure=True, info=info)
        # 照会で不明（None）な会話は、turnを終えて保持期限で解放され、  # pyfltr: allow-comment
        # 管理サービスの手元でだけ再開できるものを含む。  # pyfltr: allow-comment
        # 照会は登録簿しか読めないので、turnの区切りとして扱い、起こしの送信の結果で交代を決める。  # pyfltr: allow-comment
        if info.status not in ("completed", None):
            info = self._judged(now, info)
            if info.quota is not None:
                return self._quota_failed(now, distribution, info.quota)
            reason = f"オーケストレーターが止まった（状態: {info.status or '不明'}）"
            if info.error:
                reason += f"。エラー: {info.error}"
            return self._begin_handoff(now, distribution, reason, failure=True, info=info)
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
        """失敗したオーケストレーターの照会へ、利用上限・残高不足・認証の失敗の判定を補う。  pyfltr: allow-comment

        照会（結果が未回収なら状態ファイル、回収の後は登録簿の行）が判定を持つ。登録簿にエラーが残らない時は、回収した待機が
        待機記録の行へ記録した判定を使う。この点検の取り込みの後に回収された場合に備え、照会で判定がなければ取り込み直す。
        """
        st = self.state
        assert st.orchestrator is not None
        if info.quota is None and st.orchestrator not in st.quota_seen:
            self._ingest(now)
        seen = st.quota_seen.pop(st.orchestrator, None)
        quota = info.quota or quota_failure.from_public(seen)
        if quota is not None and quota.engine is None and info.engine is not None:
            quota = dataclasses.replace(quota, engine=info.engine)
        if seen is not None:
            self._save()
        authentication_failed = info.authentication_failed or quota_failure.is_authentication(seen)
        return dataclasses.replace(info, quota=quota, authentication_failed=authentication_failed)

    def _quota_failed(self, now: float, distribution: str, quota: quota_failure.Failure) -> Outcome:
        """オーケストレーターが利用上限・残高不足で止まった。失敗には数えない。  pyfltr: allow-comment

        拒否された接続に解除を待つ上限があれば、候補を変えずに解除まで待つ（待てば回復する接続があるため）。
        待たない上限と残高不足だけなら、拒否されたengineを外して後任を起動する。従量課金の予算が残れば従量課金だけを候補に残す。
        engineが分からないときは外す対象を決められないため、待つ上限と同じく待つ。
        """
        st = self.state
        until = _retry_at(now, quota)
        label = "利用上限" if quota.kind == quota_failure.USAGE_LIMIT else "残高不足"
        if quota.engine in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES:
            # 上限は当たったモデルの系統だけで、agents_serverが候補ごとに外す。  # pyfltr: allow-comment
            # 同じengineの他のモデルを残して後任を起動する。  # pyfltr: allow-comment
            print(f"オーケストレーターが{label}で止まった（{quota.engine}の一部のモデル）。後任を起動する", flush=True)
            return self._begin_handoff(now, distribution, f"オーケストレーターが{label}で止まった（{quota.engine}）")
        if quota.waits or quota.engine is None:
            supervisor_records.record_exhaustion(st, now, [f"{quota.engine}: {label}"])
            self._note_claude_rejection(now, quota)
            st.usage_wait_claude = quota.engine == "claude" and "payg" not in quota.connections
            st.usage_limit_until = until
            self._save()
            print(f"オーケストレーターが{label}で止まった。{clock(until)}まで待ってから後任を起動する", flush=True)
            return "continue"
        st.rejected_engines[quota.engine] = max(until, st.rejected_engines.get(quota.engine, 0.0))
        self._note_claude_rejection(now, quota)
        supervisor_payg.record_failure(st, quota, until)
        self._save()
        kept = "従量課金の接続だけを残して" if quota.engine in supervisor_payg.usable(st, now) else "外して"
        print(
            f"オーケストレーターが{label}で止まった（{quota.engine}）。{clock(until)}まで{quota.engine}を{kept}後任を起動する",
            flush=True,
        )
        return self._begin_handoff(now, distribution, f"オーケストレーターが{label}で止まった（{quota.engine}）")

    def _usage_wait_handoff(self, now: float, distribution: str, info: SessionInfo) -> Outcome | None:
        """解除まで長いときと、解除後も自動再開しないときに、停止の回数に数えず交代する。  pyfltr: allow-comment

        agents_serverは解除待ちの会話を`running`に保つため、失敗時の交代経路には入らない。
        2026-12-13、Claudeの週次上限でCodexを使えるのに巡回が84分止まった。
        """
        quota = info.quota
        if quota is None or quota.kind != quota_failure.USAGE_LIMIT:
            self.state.usage_wait_seen = None
            return None
        resets = quota.resets()
        engine = quota.engine
        if (
            engine is not None
            and engine not in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES
            and (resets is None or resets - now >= USAGE_LIMIT_HANDOFF_SECONDS)
        ):
            self._note_usage_wait(now, engine, quota, info)
            if not self._can_launch(now):
                # 会話を替えると、解除で再開する会話も失う。使える候補が戻るまで前任の再開を待つ。  # pyfltr: allow-comment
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

    def _note_usage_wait(self, now: float, engine: str, quota: quota_failure.Failure, info: SessionInfo) -> None:
        """会話が解除を待ち始めた拒否を、1回だけ記録する。  pyfltr: allow-comment

        会話を残して待つ間は、同じ拒否が点検のたびに見える。
        そのたびに記録すると、回復を確かめる起点と試し直す期限が先へ進み続け、どちらも始まらない。
        """
        st = self.state
        seen = [st.generation, info.started_at, engine, quota.limit_type, quota.resets_at]
        if seen == st.usage_wait_seen:
            return
        until = _retry_at(now, quota)
        st.usage_wait_seen = seen
        st.rejected_engines[engine] = max(until, st.rejected_engines.get(engine, 0.0))
        self._note_claude_rejection(now, quota)
        supervisor_payg.record_failure(st, quota, until)

    def _cancel_usage_handoff(self, now: float) -> Outcome | None:
        """利用上限で決めた交代の途中に前任が再開したら、後任を始めずに前任へ配送を戻す。  pyfltr: allow-comment

        起動の失敗による休止かスーパーバイザーの停止の間に解除されると、前任は次のturnを進めている。
        担当のプロセスが交代を引き受けた後なら、`running`は後任のturnなので、交代を続ける。
        """
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        info = self._orchestrator_info()
        if info.status != "running" or info.quota is not None:
            return None
        withdrawn = self._withdraw_launch(now, f"orchestrator:{st.launch_attempt}", "前任が利用上限の解除で再開した")
        if not withdrawn:
            return "continue" if withdrawn is None else None
        st.launch_attempt += 1
        st.launch_since = st.launch_payg = None
        if info.engine is not None:
            st.rejected_engines.pop(info.engine, None)
        st.pending_handoff = None
        st.launch_wait_until = st.launch_wait_candidates = None
        self._save()
        print(f"前任 {pending['predecessor']} が利用上限の解除で再開した。交代を取り消し、前任へ配送を戻す", flush=True)
        return "continue"

    def _note_claude_rejection(self, now: float, quota: quota_failure.Failure) -> None:
        if quota.engine == "claude" and quota.kind == quota_failure.USAGE_LIMIT:
            self.state.claude_rejection = {"at": now, "limit_type": quota.limit_type}

    def _track_claude_wait(self, now: float) -> None:
        """Claudeを待つ間は、回復を確かめる起点を必ず持たせる。  pyfltr: allow-comment

        待つかは期限だけから決める。待ちを作る箇所の書き忘れと、起点を書かない版が保存した状態でも、確認を始めるためである。
        """
        st = self.state
        waiting = supervisor_records.claude_wait_until(st) > now
        if waiting != (st.claude_rejection is not None):
            st.claude_rejection = {"at": now, "limit_type": None} if waiting else None
            self._save()

    def _release_recovered_claude(self, now: float) -> None:
        """Claudeの枠が解除予定より前に回復したら、除外と起動の待ちを終える。  pyfltr: allow-comment

        ユーザーがリセット権を使うと、解除予定の時刻は変わらずに枠だけが戻る。
        期限だけを見ると、枠が残るのに週の解除まで巡回が止まる。
        """
        st = self.state
        rejection = st.claude_rejection
        if rejection is None:
            return
        if supervisor_records.claude_wait_until(st) <= now:
            # この点検でまた断られた時に、前の拒否からの観測を回復の根拠にしない。  # pyfltr: allow-comment
            st.claude_rejection = None
            self._save()
            return
        if now - max(rejection["at"], self._recovery_checked_at) < supervisor_payg.CHECK_SECONDS:
            return
        self._recovery_checked_at = now
        if not self.ops.claude_recovered(rejection["limit_type"], rejection["at"]):
            return
        st.claude_rejection = None
        st.rejected_engines.pop("claude", None)
        st.rejected_payg.pop("claude", None)
        st.launch_wait_until = st.launch_wait_candidates = None
        if st.usage_limit_until is not None:
            st.usage_limit_until = now
        self._save()
        print("Claudeの利用枠が解除予定より前に回復した。除外と起動の待ちを終える", flush=True)

    def _handoff_requested(self) -> bool:
        """今のオーケストレーターが交代を求めたか。求めた後の伝言はturnの途中で届けない。  pyfltr: allow-comment"""
        request = self._read_request("handoff.json")
        return self._requested_now(request)

    def _stalled_handoff(self, now: float, info: SessionInfo) -> float | None:
        """求めた交代が、残るバックグラウンドの処理のために始まらずにいれば、求めた時刻を返す。  pyfltr: allow-comment"""
        request = self._read_request("handoff.json") if info.result_held else None
        if not self._requested_now(request):
            return None
        at = request.get("at")
        return at if isinstance(at, (int, float)) and now - at >= HANDOFF_STALL_SECONDS else None

    def _handoff_retry_due(self, now: float) -> bool:
        """前任へ配送を戻した交代を試し直せるか。使える候補がない間は待つ。  pyfltr: allow-comment"""
        st = self.state
        if st.handoff_retry_at is not None and now < st.handoff_retry_at:
            return False
        return st.launch_wait_until is None or self._await_launch_wait(now) is None

    def _can_launch(self, now: float) -> bool:
        """外していない候補か、使える従量課金があるか。確かめられない時は、起動を試す。  pyfltr: allow-comment"""
        if supervisor_payg.usable(self.state, now):
            return True
        try:
            return bool(self._stage_candidates(now))
        except OSError, ValueError:
            return True

    def _await_launch_wait(self, now: float) -> Outcome | None:
        """使える候補がない間は起動しない。期限を過ぎたらNoneを返して保留した交代か起動を続ける。  pyfltr: allow-comment"""
        st = self.state
        assert st.launch_wait_until is not None
        if now < st.launch_wait_until:
            # 待つ間に従量課金を使えるようになれば（予算の変更など）、解除を待たずに起動する。  # pyfltr: allow-comment
            if now - self._payg_checked_at < supervisor_payg.CHECK_SECONDS:
                return "continue"
            self._payg_checked_at = now
            if not supervisor_payg.usable(st, now):
                previous = st.launch_wait_candidates
                if previous is None:
                    return "continue"
                try:
                    current = self._stage_candidates(now)
                except OSError, ValueError:
                    return "continue"
                if not set(current).difference(previous):
                    if current != previous:
                        st.launch_wait_candidates = current
                        self._save()
                    return "continue"
        st.launch_wait_until = None
        st.launch_wait_candidates = None
        self._save()
        return None

    def _excluded_engines(self, now: float) -> list[str]:
        """後任の起動で外すengine。期限を過ぎた記録は消す。  pyfltr: allow-comment"""
        st = self.state
        active = {engine: until for engine, until in st.rejected_engines.items() if until > now}
        if active != st.rejected_engines:
            st.rejected_engines = active
            self._save()
        return sorted(active)

    def _await_usage_limit(self, now: float, distribution: str) -> Outcome:
        """利用上限の解除を待ち、期限の後は後任を起動する。  pyfltr: allow-comment"""
        st = self.state
        assert st.usage_limit_until is not None
        if now < st.usage_limit_until:
            if st.budget_wait is None or now < st.budget_check_at or not supervisor_payg.available("claude", "orchestrate"):
                return "continue"
            st.rejected_engines["claude"] = st.usage_limit_until
        reason = "週予算の回復による再開" if now < st.usage_limit_until else "利用上限の解除を待った後の再開"
        st.usage_limit_until = None
        st.usage_wait_claude = False
        return self._begin_handoff(now, distribution, reason)

    def _await_failure_pause(self, now: float) -> Outcome | None:
        """停止の上限による休止の間は起動しない。期限を過ぎたらNoneを返して続ける。  pyfltr: allow-comment"""
        st = self.state
        assert st.failure_pause_until is not None
        if now < st.failure_pause_until:
            return "continue"
        self.end_failure_pause("休止の時間が過ぎた")
        return None

    def end_failure_pause(self, why: str) -> None:
        """停止の上限による休止と、その理由の記録を終える。

        ユーザーが原因を直して起動し直した時に、残りの時間を待たせないよう、起動時にも呼ぶ。  pyfltr: allow-comment
        """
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
        """起動を取り下げたら真、担当のプロセスが引き受けた後なら偽、確かめられなければNoneを返す。  pyfltr: allow-comment"""
        return self._launch_operation(now, key, lambda: self.ops.withdraw(key, reason))

    def _launch_operation[T](self, now: float, key: str, operation: Callable[[], T]) -> T | None:
        try:
            result = operation()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(
                "WARNING process-loop: "
                f"オーケストレーターの起動（{key}）を照会できない: {redact_secrets(str(error))}。次の点検で照会し直す",
                flush=True,
            )
            self._failure_continues(now, LAUNCH_QUERY, LAUNCH_QUERY_LABEL, type(error).__name__, str(error), show_reason=False)
            return None
        self._failure_ended(LAUNCH_QUERY)
        return result

    def _retire_legacy_launches(self, now: float) -> None:
        """前の版が見限ったまま照会を続けていた起動を、1回だけ取り下げるか止める。  pyfltr: allow-comment"""
        st = self.state
        for key in list(st.legacy_launches):
            if self._launch_operation(now, key, lambda key=key: self.ops.retire(key) or True) is None:
                return
            st.legacy_launches.remove(key)
            self._save()

    def _record_failure(self, now: float, info: SessionInfo | None = None) -> bool:
        """停止か起動の失敗を数え、窓の中で上限に達したかを返す。`info`は止まった会話の照会。  pyfltr: allow-comment"""
        st = self.state
        supervisor_payg.record_stop(st, now, info)
        supervisor_limits.record_stop(st, now, info)
        st.auth_stops = [stop for stop in st.auth_stops if now - stop[0] < FAILURE_WINDOW_SECONDS]
        if info is not None and info.authentication_failed:
            st.auth_stops.append([now, info.engine or ""])
        st.failures = [at for at in st.failures if now - at < FAILURE_WINDOW_SECONDS] + [now]
        self._save()
        return len(st.failures) >= FAILURE_LIMIT

    def _failed(self, now: float, detail: str, cause: str | None = None) -> Outcome:
        """停止の上限に達した。失敗を数え直し、`FAILURE_PAUSE_SECONDS`だけ起動を休んでから再び試す。  pyfltr: allow-comment"""
        st = self.state
        st.failures, st.payg_stops, st.limit_stops, st.auth_stops = [], [], [], []
        st.failure_pause_until, st.failure_pause_cause = now + FAILURE_PAUSE_SECONDS, cause
        detail += f"。原因: {cause}" if cause is not None else ""
        self._save()
        atomic_write(
            self.directory / "stopped.json",
            json.dumps({"at": now, "detail": detail, "resume_at": st.failure_pause_until}, ensure_ascii=False),
        )
        # 休止の後は自動で試し直し、ユーザーの操作は変わらないため通知しない。  # pyfltr: allow-comment
        # 同じ理由で起動できない状態が続くときだけ、`_launch`が理由を添えて1回通知する。  # pyfltr: allow-comment
        print(
            "ERROR process-loop: "
            f"{detail}。{clock(st.failure_pause_until)}までオーケストレーターの起動を休み、その後に再び試す",
            flush=True,
        )
        return "continue"

    def orchestrator_sessions(self) -> set[str]:
        return {str(record["session_id"]) for record in self.state.orchestrators}

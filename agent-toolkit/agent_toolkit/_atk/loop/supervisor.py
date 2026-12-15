"""スーパーバイザーの本体。  pyfltr: allow-comment

常駐のオーケストレーター（agents_server上のLLMのセッション）を起こし、交代させ、生かしておく。

スーパーバイザーは判断をしない。担当のturn終了・ユーザーの伝言・時刻の契機・定期の仕事の期日をオーケストレーターのturnの区切りで1通にまとめて送り
（結果の保留中はすぐに、モデルのturnが続く間は最古の項目が`DELIVERY_DEADLINE_SECONDS`を超えた時か、
定期の仕事が単独で起こす期限（`periodic.due_jobs`）を過ぎたときに送る）、
オーケストレーターが止まったか交代を求めたときに後任を起動するだけである（設計は`docs/development/design-process-loop-llm-orchestrator.md`）。
スーパーバイザーの記録（`state.json`）は配送の読み位置とオーケストレーターの会話IDだけで、
レーンとWIの状態は持たない（正はレーンの登録・WIのリース・Git）。
起こしは送る前に項目を記録し、当該の送信の受理を確かめたときだけ消し込む。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import subprocess
import traceback
import uuid
from typing import Any

from agent_toolkit._atk import candidate_exclusions
from agent_toolkit._atk.loop import (
    judgment,
    periodic,
    retention,
    state_file,
    supervisor_limits,
    supervisor_payg,
    supervisor_records,
    supervisor_streaks,
)
from agent_toolkit._atk.loop.service import LOGS_COMMAND
from agent_toolkit._atk.loop.supervisor_inbox import Inbox
from agent_toolkit._atk.loop.supervisor_lines import clock, integration_line, item_line, kept_line, periodic_line
from agent_toolkit._atk.loop.supervisor_records import (
    DELIVERED,
    DELIVERY_DEADLINE_SECONDS,
    DIRECTIVE_HEADING,
    FAILURE_PAUSE_SECONDS,
    FAILURE_WINDOW_SECONDS,
    IN_TURN_RETRY_SECONDS,
    KEPT_HEADING,
    LAUNCH_TIMEOUT_SECONDS,
    SEND_FAILED,
    SEND_FAILURE_LIMIT_SECONDS,
    Operations,
    Outcome,
    SessionInfo,
    WakeAttempt,
    WakeResult,
    deliverable,
    load,
)
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import context_policy, progress_service_load, quota_failure
from agent_toolkit._common.atomic_file import atomic_write

WORK_DIRECTORY = "work"
"""オーケストレーターの作業ディレクトリの、スーパーバイザーの記録の中の名前。  pyfltr: allow-comment

hookはオーケストレーターの判別に使う。
"""
FAILURE_LIMIT = 3
"""`FAILURE_WINDOW_SECONDS`内にこの回数止まったら、起こし直しを`FAILURE_PAUSE_SECONDS`休む。  pyfltr: allow-comment"""
DISTRIBUTION_QUIET_SECONDS = 600
DISTRIBUTION_LIMIT_SECONDS = 1800
"""配布物の更新による交代は、最後の変化からQUIETたつか、最初の不一致からLIMITたった後のturnの区切りで行う。

手元の統合は数分おきの塊で起きるので、塊の途中で交代せず1回にまとめる。変化が続いても修正が届くまでの遅れはLIMITで抑える。
pyfltr: allow-comment
"""
USAGE_LIMIT_WAIT_SECONDS = 1800
"""利用上限・残高不足の解除予定時刻が取れない時に、待つか、拒否されたengineを外しておく間隔。  pyfltr: allow-comment"""
USAGE_LIMIT_HANDOFF_SECONDS = 900
"""解除待ちがこの長さ以上なら、同じ会話の再開を待たずに後任を起動する。  pyfltr: allow-comment"""
USAGE_LIMIT_RESUME_GRACE_SECONDS = 600
"""`running`のまま利用上限の解除を待つオーケストレーターを、解除予定からこの時間を過ぎても再開しなければ後任へ替える。

agents_serverは解除の直後に会話を再開するため、その再開と重ならない時間を置く。  pyfltr: allow-comment
"""
LABEL = "オーケストレーター"
LAUNCH = "launch"
LAUNCH_LABEL = "オーケストレーターの起動"
LAUNCH_QUERY = "launch_query"
"""起動の成否を照会できない失敗。成否が分からないため試行番号を進めず、次の点検で同じ起動を照会する。  pyfltr: allow-comment"""
LAUNCH_QUERY_LABEL = "オーケストレーターの起動照会"
INFO = "info"
INFO_LABEL = "オーケストレーターの状態の照会"
WAKE_RECEIPT = "wake_receipt"
WAKE_RELEASE = "wake_release"
STEP = "step"
STEP_LABEL = "スーパーバイザーの点検"
STOPS = "stops"
STOPS_LABEL = "オーケストレーター"
UNREACHABLE = "unreachable"
"""agents_serverへ照会できなかった。オーケストレーターが止まったとは見なさず、次の点検で確かめ直す。  pyfltr: allow-comment"""

BOOT_PROMPT = "`agent-toolkit:process-loop`スキルを読み、その手順に従ってオーケストレーターとして動く。"

CONTRACT = """# process-loopのオーケストレーターの作業契約

目的: WIの処理を選定から公開まで進め、ユーザーへ届く有益な完了と新しい知見を増やし、コストと無益な残存情報を減らす。
制約: ユーザーの時間・費用・計算資源。状態はレーンの登録・WIのリース・Gitに置き、会話に持たない。
"""


class Supervisor(Inbox):
    def __init__(
        self,
        directory: pathlib.Path,
        ops: Operations,
        *,
        state_dir: pathlib.Path | None = None,
        box: pathlib.Path | None = None,
    ) -> None:
        """`state_dir`を渡すと、最初の点検でその配下の旧方式の記録を消す。  pyfltr: allow-comment

        `directory`は`<state_dir>/process-loop/supervisor`である。
        `box`は`tell`の伝言の共有の受付を持つprivate-notesで、Noneなら伝言を扱わない。
        """
        self.directory = directory
        self.ops = ops
        self.state_dir = state_dir
        self.box = box
        self._box_polled_at = None
        self._payg_checked_at = float("-inf")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / WORK_DIRECTORY).mkdir(exist_ok=True)
        self.state = load(directory)
        if self.state.periodic_origin is None and self.state.orchestrators:
            self.state.periodic_origin = float(self.state.orchestrators[0].get("started_at") or 0) or None
        self._save()
        self._legacy_done = False
        self._swept_at: float | None = None

    @property
    def supervisor_id(self) -> str:
        return self.state.supervisor_id

    def _save(self) -> None:
        atomic_write(self.directory / state_file.NAME, json.dumps(dataclasses.asdict(self.state), ensure_ascii=False))

    def step(self, now: float, distribution: str) -> Outcome:
        """1回の点検。想定外の例外でもプロセスを終えず、保存済みの状態へ戻して次の点検でやり直す。  pyfltr: allow-comment

        プロセスを起動し直した時と同じ復帰である（状態は`state.json`だけにあり、どの時点でも起動し直せる）。
        端末で動かすときは、終わったプロセスを起動し直す仕組みがない。
        """
        try:
            outcome = self._step(now, distribution)
            self._failure_ended(STEP)
            self._reconcile_failure_questions(now)
        except Exception as error:  # noqa: BLE001  # 常駐を終えないため
            traceback.print_exc()
            self.state = load(self.directory)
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

    def retries_at_check_interval(self) -> bool:
        """照会か点検が失敗し続けている間は、起動の途中でも通常の点検の間隔で試し直す。  pyfltr: allow-comment"""
        return any(key in self.state.failure_streaks for key in (LAUNCH_QUERY, STEP, WAKE_RELEASE))

    def _take_stop(self) -> bool:
        path = self.directory / "stop.json"
        if not path.exists():
            return False
        path.unlink(missing_ok=True)
        return True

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
        self._reconcile_wakes(now)
        self._ingest(now)
        self._housekeep(now)
        self._reap_abandoned(now)
        self._observe_distribution(now, distribution)
        self._audit(now)
        self._stamp_pending(now)
        if self._without_turn() and self._take_stop():
            return "stop"
        if st.failure_pause_until is not None and (paused := self._await_failure_pause(now)) is not None:
            return paused
        # 交代の途中でも、使える候補がなく待つ間は起動を試さない。  # pyfltr: allow-comment
        if st.launch_wait_until is not None and (waited := self._await_launch_wait(now)) is not None:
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
        if info.status in ("running", "pending", "starting"):
            # 会話の中で利用上限の解除を待つ間は、状態が`running`でもモデルのturnは進んでいない。  # pyfltr: allow-comment
            if info.quota is not None and info.quota.kind == quota_failure.USAGE_LIMIT and self._take_stop():
                return "stop"
            if info.status == "running" and st.send_failed_since is not None:
                st.send_failed_since = None
                self._save()
            if info.status == "running" and (handoff := self._usage_wait_handoff(now, distribution, info)) is not None:
                return handoff
            # 交代は保留中のバックグラウンドの処理も止めるので、turnの区切りまで待つ。  # pyfltr: allow-comment
            if (
                info.status == "running"
                and (info.result_held or self._overdue(now) or any(item.standalone for item in self._due_jobs(now)))
                and (st.in_turn_retry_at is None or now >= st.in_turn_retry_at)
            ):
                return self._wake(now, distribution, info, in_turn=True)
            return "continue"
        if self._take_stop():
            return "stop"
        # 照会で不明（None）な会話は、turnを終えて保持期限で解放され、  # pyfltr: allow-comment
        # 管理サービスの手元でだけ再開できるものを含む。  # pyfltr: allow-comment
        # 照会は登録簿しか読めないので、turnの区切りとして扱い、起こしの送信の結果で交代を決める。  # pyfltr: allow-comment
        if info.status not in ("completed", None):
            info = self._judged(now, info)
            if info.quota is not None:
                return self._quota_failed(now, distribution, info.quota)
            return self._begin_handoff(
                now, distribution, f"オーケストレーターが止まった（状態: {info.status or '不明'}）", failure=True, info=info
            )
        if (request := self._read_request("handoff.json")) is not None:
            if request.get("session_id") == st.orchestrator:
                outcome = self._begin_handoff(now, distribution, "オーケストレーターの求め", note=str(request.get("note", "")))
                (self.directory / "handoff.json").unlink(missing_ok=True)
                return outcome
            (self.directory / "handoff.json").unlink(missing_ok=True)
        if self._distribution_settled(now):
            return self._begin_handoff(now, distribution, "配布物の更新")
        if info.tokens is not None and info.tokens >= context_policy.rotation_ceiling(info.window):
            return self._begin_handoff(now, distribution, f"コンテキスト使用量{int(info.tokens)}が上限を超えた")
        return self._wake(now, distribution, info)

    def _stamp_pending(self, now: float) -> None:
        """溜まった時刻を持たない項目へ今の時刻を付ける。配送の期限と監査役の途絶の判定に使う。  pyfltr: allow-comment"""
        stamped = False
        for item in self.state.pending:
            if "queued_at" not in item:
                item["queued_at"] = now
                stamped = True
        if stamped:
            self._save()

    def _overdue(self, now: float) -> bool:
        held = self.state.held_wake_items()
        stamps = [
            float(item["queued_at"])
            for item in self.state.pending
            if item["id"] not in held and deliverable(item) and "queued_at" in item
        ]
        return bool(stamps) and now - min(stamps) >= DELIVERY_DEADLINE_SECONDS

    def _reconcile_wakes(self, now: float) -> None:
        st = self.state
        for ident, attempt in list(st.wake_attempts.items()):
            if ident == "legacy":
                continue
            result = self.ops.wake_status(attempt["session"], ident)
            if result != WakeResult.UNCONFIRMED:
                self._settle_wake(ident, result, attempt)
        if st.wake_attempts:
            attempts = ", ".join(
                f"{attempt['session']} / {ident} / {', '.join(attempt['items']) or '項目なし'}"
                for ident, attempt in st.wake_attempts.items()
            )
            self._failure_continues(
                now,
                WAKE_RECEIPT,
                "オーケストレーターを起こす伝言の受理照会",
                "配送の成否を確定できない",
                attempts,
                notify_user=False,
                hint="当該の宛先と配送IDの受理か、確定未配送の記録を次の点検で確認する。時刻や会話状態だけでは再送しない",
            )
        else:
            self._failure_ended(WAKE_RECEIPT)

    def _judged(self, now: float, info: SessionInfo) -> SessionInfo:
        """失敗したオーケストレーターの照会へ、利用上限・残高不足・認証の失敗の判定を補う。  pyfltr: allow-comment

        結果が未回収なら照会（状態ファイルの行）が判定を持つ。rootの待機が回収した後は照会に残らず、回収した待機が
        待機記録の行へ判定を記録している。この点検の取り込みの後に回収された場合に備え、照会で失敗を見たら取り込み直す。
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
        until = quota.retry_at(now, USAGE_LIMIT_WAIT_SECONDS)
        label = "利用上限" if quota.kind == quota_failure.USAGE_LIMIT else "残高不足"
        if quota.engine in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES:
            # 上限は当たったモデルの系統だけで、agents_serverが候補ごとに外す。  # pyfltr: allow-comment
            # 同じengineの他のモデルを残して後任を起動する。  # pyfltr: allow-comment
            print(f"オーケストレーターが{label}で止まった（{quota.engine}の一部のモデル）。後任を起動する", flush=True)
            return self._begin_handoff(now, distribution, f"オーケストレーターが{label}で止まった（{quota.engine}）")
        if quota.waits or quota.engine is None:
            supervisor_records.record_exhaustion(st, now, [f"{quota.engine}: {label}"])
            st.usage_limit_until = until
            self._save()
            print(f"オーケストレーターが{label}で止まった。{clock(until)}まで待ってから後任を起動する", flush=True)
            return "continue"
        st.rejected_engines[quota.engine] = max(until, st.rejected_engines.get(quota.engine, 0.0))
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
            return None
        resets = quota.resets()
        engine = quota.engine
        # 起こしの判定を保留した前任は正式なturn終了まで解放できない。交代待ちに入ると追送も止まる。  # pyfltr: allow-comment
        if (
            not self.state.wake_release_required
            and engine is not None
            and engine not in candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES
            and (resets is None or resets - now >= USAGE_LIMIT_HANDOFF_SECONDS)
        ):
            until = quota.retry_at(now, USAGE_LIMIT_WAIT_SECONDS)
            rejected = self.state.rejected_engines
            rejected[engine] = max(until, rejected.get(engine, 0.0))
            supervisor_payg.record_failure(self.state, quota, until)
            return self._begin_handoff(now, distribution, f"利用上限の解除まで15分以上または予定不明（{engine}）")
        if resets is None or now < resets + USAGE_LIMIT_RESUME_GRACE_SECONDS:
            return None
        print(f"オーケストレーターが利用上限の解除予定（{clock(resets)}）を過ぎても再開しない。後任を起動する", flush=True)
        return self._begin_handoff(now, distribution, "利用上限の解除予定を過ぎても再開しない")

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
                return "continue"
        st.launch_wait_until = None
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
            return "continue"
        st.usage_limit_until = None
        return self._begin_handoff(now, distribution, "利用上限の解除を待った後の再開")

    def _await_failure_pause(self, now: float) -> Outcome | None:
        """停止の上限による休止の間は起動しない。期限を過ぎたらNoneを返して続ける。  pyfltr: allow-comment"""
        st = self.state
        assert st.failure_pause_until is not None
        if now < st.failure_pause_until:
            return "continue"
        st.failure_pause_until = st.failure_pause_cause = None
        self._save()
        (self.directory / "stopped.json").unlink(missing_ok=True)
        print("停止の上限による休止を終え、オーケストレーターの起動を再び試す", flush=True)
        return None

    def record_service_scope(self, scope: str) -> None:
        self.state.service_scope = scope
        self._save()

    def _observe_distribution(self, now: float, distribution: str) -> None:
        """採用済みの配布物との不一致と、値が変わった時刻を記録する。  pyfltr: allow-comment

        オーケストレーターのturnの実行中も記録する。
        """
        st = self.state
        if distribution == st.distribution:
            if st.distribution_seen is None:
                return
            st.distribution_seen = st.distribution_first_at = st.distribution_changed_at = None
        elif distribution != st.distribution_seen:
            st.distribution_first_at = now if st.distribution_first_at is None else st.distribution_first_at
            st.distribution_seen, st.distribution_changed_at = distribution, now
        else:
            return
        self._save()

    def _distribution_settled(self, now: float) -> bool:
        st = self.state
        if st.distribution_first_at is None or st.distribution_changed_at is None:
            return False
        return (
            now - st.distribution_changed_at >= DISTRIBUTION_QUIET_SECONDS
            or now - st.distribution_first_at >= DISTRIBUTION_LIMIT_SECONDS
        )

    def _write_contract(self) -> pathlib.Path:
        """契約を、固定の目的・制約と、届けた続けて守る指示と、記録された判断から書く。  pyfltr: allow-comment"""
        contract = self.directory / "contract.md"
        text = CONTRACT
        if self.state.kept:
            rows = [kept_line(item) for item in self.state.kept]
            text += f"\n{KEPT_HEADING}\n\n解除の知らせが届くまで、交代の後も従うユーザーの指示。\n\n" + "\n".join(rows) + "\n"
        if decisions := judgment.directives(self.directory):
            rows = [f"- [{row['id']}] {clock(row['at'])}記録: {row['text']}" for row in decisions]
            text += (
                f"\n{DIRECTIVE_HEADING}\n\n前任までのオーケストレーターが残した、レーンへの指示の改訂など交代の後も有効な判断。"
                "起動時の記録（レーンの固有指示など）と矛盾すればこちらを優先し、当てはまらなくなれば外す。\n\n"
                + "\n".join(rows)
                + "\n"
            )
        with contextlib.suppress(OSError):
            if contract.read_text(encoding="utf-8") == text:
                return contract
        atomic_write(contract, text)
        return contract

    def _arguments(self, excluded: list[str] | None = None, payg: list[str] | None = None) -> dict[str, Any]:
        contract = self._write_contract()
        arguments: dict[str, Any] = {
            "cwd": str(self.directory / WORK_DIRECTORY),
            "mode": "delegate",
            "model_type": "orchestrate",
            "prompt": BOOT_PROMPT,
            "whole_contract_path": str(contract),
            "label": LABEL,
        }
        if excluded:
            arguments["excluded_engines"] = excluded
        if payg:
            arguments["payg_only_engines"] = payg
        return arguments

    def _launch(self, now: float) -> tuple[str | None, Outcome | None]:
        """オーケストレーターを起動する。  pyfltr: allow-comment

        要求は試行番号ごとに1回で、失敗が確定したときだけ次の番号で起動し直す。
        照会できない間は成否が分からないため、番号を進めずに次の点検で同じ要求を照会する（進めると二重に起動しうる）。
        """
        st = self.state
        key = f"orchestrator:{st.launch_attempt}"
        excluded = self._excluded_engines(now)
        payg = supervisor_payg.usable(st, now)
        # 従量課金だけで試すengineの結果は、外したengineと違い、起動できない理由の判定に使う。  # pyfltr: allow-comment
        skipped = [engine for engine in excluded if engine not in payg]
        supervisor_payg.record_request(st, payg)
        self._save()
        launch = self._query_launch(now, key, self._arguments(skipped, payg))
        if launch is None:
            return None, None
        if launch.state == "started" and launch.session_id:
            self._failure_ended(LAUNCH)
            st.orchestrator_payg = st.launch_payg["engines"] if st.launch_payg is not None else []
            st.launch_payg = None
            st.launch_attempt += 1
            st.launch_since = None
            supervisor_records.record_exhaustion(st, now, [])
            if st.launch_wait_engines is not None:
                st.launch_wait_engines = None
                print("利用上限・残高不足による起動の待機を終え、後任を起動した", flush=True)
            return launch.session_id, None
        quota, rejected = supervisor_records.launch_quota(launch, skipped)
        if quota:
            supervisor_records.record_exhaustion(st, now, supervisor_records.blocked_connections(launch, skipped))
            self._failure_ended(LAUNCH)
            # 使える候補が利用上限・残高不足でない。失敗に数えず、外したengineが回復しうるまで  # pyfltr: allow-comment
            # 起動を試さない。  # pyfltr: allow-comment
            # 外したengineを戻す時刻と起動を試し直す時刻を同じ値から決める。  # pyfltr: allow-comment
            # 別々に決めると、試し直すときにまだ外れていて起動できない。  # pyfltr: allow-comment
            releases = supervisor_records.launch_releases(launch, rejected, now, USAGE_LIMIT_WAIT_SECONDS)
            for engine in rejected - candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES:
                st.rejected_engines[engine] = max(releases[engine], st.rejected_engines.get(engine, 0.0))
            supervisor_payg.record_launch(st, {*rejected, *payg}, now + USAGE_LIMIT_WAIT_SECONDS)
            payg_retry = [now + USAGE_LIMIT_WAIT_SECONDS] if payg else []
            st.launch_wait_until = min(
                [*st.rejected_engines.values(), *releases.values(), *payg_retry], default=now + USAGE_LIMIT_WAIT_SECONDS
            )
            st.launch_attempt += 1
            st.launch_since = None
            engines = sorted(st.rejected_engines)
            # 同じ組で待ちと試行を繰り返す間は、journalへ書き直さない。  # pyfltr: allow-comment
            if engines != st.launch_wait_engines:
                st.launch_wait_engines = engines
                items = (launch.failure or {}).get("excluded") or ()
                reasons = "; ".join(
                    sorted({str(item["reason"]) for item in items if isinstance(item, dict) and item.get("reason")})
                )
                print(
                    f"利用上限・残高不足で使える候補が無い（外したengine: {', '.join(engines) or 'なし'}）。"
                    f"{clock(st.launch_wait_until)}まで後任を起動せずに待ち、その後に"
                    f"起動を試し直す（同じ組の間は記録しない）。理由: {reasons or '不明'}",
                    flush=True,
                )
            self._save()
            return None, None
        if launch.state != "failed":
            if st.launch_since is None:
                st.launch_since = now
                self._save()
            if now - st.launch_since < LAUNCH_TIMEOUT_SECONDS:
                return None, None
            st.abandoned.append(key)
        st.launch_attempt += 1
        st.launch_since = None
        self._failure_continues(
            now,
            LAUNCH,
            LAUNCH_LABEL,
            supervisor_records.launch_failure_reason(launch, skipped),
            launch.detail,
            hint="atk agents listで管理サービスが応答するかと、理由のengineを使えるかを確かめる",
            stale_after=supervisor_streaks.LAUNCH_FAILURE_STALE_SECONDS,
        )
        if self._record_failure(now):
            return None, self._failed(now, f"オーケストレーターを起動できない（{launch.state}）: {launch.detail}")
        return None, None

    def _query_launch(self, now: float, key: str, arguments: dict[str, Any]) -> supervisor_records.Launch | None:
        try:
            launch = self.ops.start(key, arguments)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"オーケストレーターの起動（{key}）を照会できない: {error}。次の点検で照会し直す", flush=True)
            self._failure_continues(now, LAUNCH_QUERY, LAUNCH_QUERY_LABEL, type(error).__name__, str(error), show_reason=False)
            return None
        self._failure_ended(LAUNCH_QUERY)
        return launch

    def _reap_abandoned(self, now: float) -> None:
        """失敗とみなした起動のオーケストレーターが後から現れたら止める。  pyfltr: allow-comment

        オーケストレーターは常に1つにする。
        """
        st = self.state
        kept = []
        for key in st.abandoned:
            launch = self._query_launch(now, key, self._arguments())
            if launch is None:
                kept.append(key)
            elif launch.state == "started" and launch.session_id:
                if launch.session_id != st.orchestrator:
                    self._discard(launch.session_id)
            elif launch.state != "failed":
                kept.append(key)
        if kept != st.abandoned:
            st.abandoned = kept
            self._save()

    def _start(self, now: float, distribution: str) -> Outcome:
        session, stopped = self._launch(now)
        if session is not None:
            self._adopt(session, now, distribution, reason="起動", predecessor=None)
        return stopped or "continue"

    def _begin_handoff(
        self,
        now: float,
        distribution: str,
        reason: str,
        *,
        note: str | None = None,
        failure: bool = False,
        info: SessionInfo | None = None,
    ) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        requires_release = st.wake_release_required
        if not failure:
            self._failure_ended(STOPS)
        elif self._record_failure(now, info) and not supervisor_payg.drop_failing_engine(st, now) and not requires_release:
            self.ops.stop(st.orchestrator)
            # 休止の後も止まり続けるなら、ユーザーが原因を確かめられるよう1回だけ通知する。  # pyfltr: allow-comment
            # 利用上限に起因する停止は枠のリセットで戻るため、記録と表示だけにする。  # pyfltr: allow-comment
            cause = supervisor_limits.cause(st)
            self._failure_continues(
                now,
                STOPS,
                STOPS_LABEL,
                "起動しても止まる",
                cause or reason,
                notify_user=cause is None,
                hint=f"{LOGS_COMMAND}（前景起動では起動元の端末）で止まった理由を確かめる",
                stale_after=supervisor_streaks.STOPS_FAILURE_STALE_SECONDS,
            )
            return self._failed(now, f"オーケストレーターが{FAILURE_LIMIT}回止まった。最後: {reason}", cause)
        st.pending_handoff = {"predecessor": st.orchestrator, "reason": reason, "note": note or ""}
        if requires_release:
            st.pending_handoff["release"] = "waiting"
        self._save()
        return self._continue_handoff(now, distribution)

    def _continue_handoff(self, now: float, distribution: str) -> Outcome:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        if pending.get("release") == "waiting":
            if not self.ops.release_predecessor(pending["predecessor"]):
                self._failure_continues(
                    now,
                    WAKE_RELEASE,
                    "前任オーケストレーターの書き込みの解放確認",
                    "終了と解放を確定できない",
                    pending["predecessor"],
                    notify_user=False,
                    hint="前任の正式なturn終了と書き込み資源の解放を次の点検で確認する。後任はまだ起動しない",
                )
                return "continue"
            pending["release"] = "done"
            self._save()
        self._failure_ended(WAKE_RELEASE)
        # 後任は会話を引き継がずに新しく起動する。  # pyfltr: allow-comment
        # 状態はレーンの登録・WI・Gitにあり、所有はスーパーバイザーの会話IDにあるため。  # pyfltr: allow-comment
        session, stopped = self._launch(now)
        if session is None:
            self._save()
            return stopped or "continue"
        st.rotation_notice = dict(pending)
        st.pending_handoff = None
        self._adopt(session, now, distribution, reason=pending["reason"], predecessor=pending["predecessor"])
        if pending.get("release") != "done":
            self.ops.stop(pending["predecessor"])
        return "continue"

    def _adopt(self, session_id: str, now: float, distribution: str, *, reason: str, predecessor: str | None) -> None:
        st = self.state
        self._claim_early_end(session_id)
        st.orchestrator = session_id
        st.generation += 1
        st.distribution = distribution
        st.distribution_seen = st.distribution_first_at = st.distribution_changed_at = None
        st.token_notice = False
        st.send_failed_since = None
        st.wake_release_required = False
        st.last_wake_at = now
        st.quota_seen = {}
        if st.periodic_origin is None:
            st.periodic_origin = now
        st.orchestrators.append(
            {
                "generation": st.generation,
                "session_id": session_id,
                "started_at": now,
                "reason": reason,
                "predecessor": predecessor,
            }
        )
        self._save()

    def _record_failure(self, now: float, info: SessionInfo | None = None) -> bool:
        """停止か起動の失敗を数え、窓の中で上限に達したかを返す。`info`は止まった会話の照会。  pyfltr: allow-comment"""
        st = self.state
        supervisor_payg.record_stop(st, now, info)
        supervisor_limits.record_stop(st, now, info)
        st.failures = [at for at in st.failures if now - at < FAILURE_WINDOW_SECONDS] + [now]
        self._save()
        return len(st.failures) >= FAILURE_LIMIT

    def _failed(self, now: float, detail: str, cause: str | None = None) -> Outcome:
        """停止の上限に達した。失敗を数え直し、`FAILURE_PAUSE_SECONDS`だけ起動を休んでから再び試す。  pyfltr: allow-comment"""
        st = self.state
        st.failures, st.payg_stops, st.limit_stops = [], [], []
        st.failure_pause_until, st.failure_pause_cause = now + FAILURE_PAUSE_SECONDS, cause
        detail += f"。原因: {cause}" if cause is not None else ""
        self._save()
        atomic_write(
            self.directory / "stopped.json",
            json.dumps({"at": now, "detail": detail, "resume_at": st.failure_pause_until}, ensure_ascii=False),
        )
        # 休止の後は自動で試し直し、ユーザーの操作は変わらないため通知しない。  # pyfltr: allow-comment
        # 同じ理由で起動できない状態が続くときだけ、`_launch`が理由を添えて1回通知する。  # pyfltr: allow-comment
        print(f"{detail}。{clock(st.failure_pause_until)}までオーケストレーターの起動を休み、その後に再び試す", flush=True)
        return "continue"

    def orchestrator_sessions(self) -> set[str]:
        return {str(record["session_id"]) for record in self.state.orchestrators}

    def _housekeep(self, now: float) -> None:
        """起動後の最初の点検で旧方式の記録を消し、周期ごとに期限を過ぎた記録と世代を消す。  pyfltr: allow-comment

        配達前の項目が指す本文、交代の途中と今の世代の引き継ぎは期限を過ぎても残す。
        """
        loop = self.directory.parent
        if not self._legacy_done and self.state_dir is not None:
            self._legacy_done = True
            self._adopt_legacy_scheduler(self.state_dir / "process-loop" / "state.json")
            for path in retention.remove_legacy(self.state_dir, _report):
                print(f"旧方式のprocess-loopの記録を消した: {path}", flush=True)
        if self._swept_at is not None and now - self._swept_at < retention.SWEEP_INTERVAL_SECONDS:
            return
        self._swept_at = now
        removed = retention.sweep(loop, now, self._kept_files(), self.ops.registered_lanes(), _report)
        if removed:
            print(f"保持期間を過ぎたprocess-loopの記録を{len(removed)}件消した", flush=True)
        self._prune_orchestrators(now)

    def _adopt_legacy_scheduler(self, path: pathlib.Path) -> None:
        st = self.state
        if st.legacy_scheduler_id is not None:
            return
        try:
            value = json.loads(path.read_text(encoding="utf-8")).get("scheduler_id")
        except OSError, ValueError, AttributeError:
            return
        if isinstance(value, str) and value:
            st.legacy_scheduler_id = value
            self._save()

    def _kept_files(self) -> list[pathlib.Path]:
        st = self.state
        kept = [pathlib.Path(str(item[key])) for item in st.pending for key in ("body", "notices") if item.get(key)]
        for notice in (st.rotation_notice, st.pending_handoff):
            if notice and notice.get("note"):
                kept.append(pathlib.Path(notice["note"]))
        handoffs = self.directory / "handoffs"
        if st.orchestrator:
            kept.append(handoffs / f"{st.orchestrator}.md")
        if st.orchestrators and st.orchestrators[-1].get("predecessor"):
            kept.append(handoffs / f"{st.orchestrators[-1]['predecessor']}.md")
        return kept

    def _prune_orchestrators(self, now: float) -> None:
        """次の世代へ替わってから保持期間を過ぎた世代を`orchestrators`から除く。今の世代は残す。  pyfltr: allow-comment"""
        st = self.state
        rows = st.orchestrators
        drop = 0
        while drop < len(rows) - 1 and now - float(rows[drop + 1].get("started_at") or now) >= retention.RETENTION_SECONDS:
            drop += 1
        if not drop:
            return
        st.orchestrators = rows[drop:]
        st.orchestrators_pruned_until = float(st.orchestrators[0].get("started_at") or now)
        self._save()

    def _wake(self, now: float, distribution: str, info: SessionInfo, *, in_turn: bool = False) -> Outcome:
        """`in_turn`は会話が実行中（モデルのturnの途中か結果の保留中）の送信。  pyfltr: allow-comment

        届かなくても交代せずに送り直しを待つ。
        """
        st = self.state
        assert st.orchestrator is not None
        held = st.held_wake_items()
        items = [item for item in st.pending if item["id"] not in held]
        # 監査役の結果は返却の本文を含むので末尾に置く。  # pyfltr: allow-comment
        # 画面は最初の監査の行より前の行を他の項目として数える。  # pyfltr: allow-comment
        # 伝言のない結果だけでは起こさない。  # pyfltr: allow-comment
        lines = [item_line(item) for item in items if "audit" not in item]
        audits = [item_line(item) for item in items if "audit" in item]
        loud = any("audit" in item and not item.get("quiet") for item in items)
        rotation = st.rotation_notice
        if rotation is not None and any(
            attempt["rotation"] == rotation["predecessor"] for attempt in st.wake_attempts.values()
        ):
            rotation = None
        if rotation is not None:
            note = rotation.get("note") or "（無し）"
            line = f"- 交代: 前任 {rotation['predecessor']} から引き継いだ（理由: {rotation['reason']}）。引き継ぎ: {note}"
            if rotation.get("note"):
                line += (
                    "\n  初回に引き継ぎと新着の改善点を処置済みも含む受付（atk run-script improvement-intake -- list）"
                    "と照合し、未登録分だけをcaptureし、未処置分をdecideする。"
                )
            lines.insert(0, line)
        cutoff, slot = process_loop_release.release_cutoff(now)
        cutoff_due = st.last_wake_at < cutoff <= now and not any(
            attempt["cutoff"] == cutoff for attempt in st.wake_attempts.values()
        )
        if cutoff_due:
            lines.append(
                f"- リリースの便（{clock(slot)}）の締切（{clock(cutoff)}）を過ぎた。"
                "agent-toolkit:process-wi/SKILL.md「公開の時機と単位（オーケストレーターの判断基準）」で、この便のリリースを決める。"
            )
        due = self._due_jobs(now)
        sent_periodic: dict[str, float | None] = {}
        if lines or loud or any(item.standalone for item in due):
            for item in due:
                job, done = item.job, item.last
                sent_periodic[job.key] = done
                lines.append(periodic_line(job, done))
                if job.key == periodic.SHORTFALL_JOB:
                    lines += self.ops.throughput_shortfall(now)
        tokens_over = context_policy.boundary_due(info.tokens)
        load_seen = self._load_notice(lines) if lines or loud else None
        if lines or loud:
            lines += [integration_line(*group) for group in self.ops.integration_queue()]
        token_notice = (
            (bool(lines) or loud)
            and tokens_over
            and not st.token_notice
            and not any(
                attempt["session"] == st.orchestrator and attempt["token_notice"] for attempt in st.wake_attempts.values()
            )
        )
        if token_notice:
            lines.append(
                f"- コンテキスト使用量が{int(info.tokens or 0)}で目安{context_policy.BOUNDARY_TOKENS}を超えた。"
                "作業の区切りで引き継ぎを書き、atk wi process-loop handoff --file <ファイル>で交代を求める。"
            )
        probe = (
            not lines
            and not loud
            and info.status is None
            and not any(attempt["session"] == st.orchestrator for attempt in st.wake_attempts.values())
        )
        if probe:
            lines.append("- 確認: 解放された会話が送信で再開できるかを確かめるために起こした。新しい契機は無い。")
        if not lines and not loud:
            return "continue"
        lines += audits
        attempt = WakeAttempt(
            session=st.orchestrator,
            items=[item["id"] for item in items],
            at=now,
            periodic=sent_periodic,
            rotation=rotation["predecessor"] if rotation is not None else None,
            cutoff=cutoff if cutoff_due else None,
            load_seen=load_seen or {},
            token_notice=token_notice,
        )
        text = f"[スーパーバイザーから {clock(now)}]\n" + "\n".join(lines)
        if in_turn:
            return self._steer(text, attempt)
        return self._send_wake(text, attempt, distribution, info)

    def _steer(self, text: str, attempt: WakeAttempt) -> Outcome:
        now = attempt["at"]
        delivery = self.ops.send(attempt["session"], text)
        self._track_send_failure(now, delivery == SEND_FAILED)
        if delivery in DELIVERED:
            self._accept_wake(attempt)
        else:
            self.state.in_turn_retry_at = now + IN_TURN_RETRY_SECONDS
            print(f"実行中のオーケストレーターへ伝言を届けられなかった（{delivery}）。送り直すかturnの区切りで送る", flush=True)
        self._save()
        return "continue"

    def _send_wake(self, text: str, attempt: WakeAttempt, distribution: str, info: SessionInfo) -> Outcome:
        st = self.state
        now = attempt["at"]
        st.wake_sequence += 1
        ident = f"{st.supervisor_id}-wake-{st.wake_sequence}-{uuid.uuid4().hex}"
        st.wake_attempts[ident] = attempt
        prior_release_required = st.wake_release_required
        st.wake_release_required = True
        self._save()
        result = self.ops.send_wake(attempt["session"], text, ident)
        self._track_send_failure(now, result == WakeResult.RETRY)
        if result == WakeResult.UNCONFIRMED:
            print(
                f"起こす伝言の成否を保留する（宛先: {attempt['session']}、配送ID: {ident}）。次の点検で同じ配送を照会する",
                flush=True,
            )
            return "continue"
        st.wake_release_required = prior_release_required
        self._settle_wake(ident, result, attempt)
        if result == WakeResult.HANDOFF:
            return self._begin_handoff(
                now, distribution, "オーケストレーターへ起こす伝言を届けられない（未配送確定）", failure=True, info=info
            )
        if result == WakeResult.RETRY:
            if st.send_failed_since is None:
                st.send_failed_since = now
                self._save()
            if now - st.send_failed_since >= SEND_FAILURE_LIMIT_SECONDS:
                minutes = SEND_FAILURE_LIMIT_SECONDS // 60
                return self._begin_handoff(
                    now,
                    distribution,
                    f"オーケストレーターへの送信が{minutes}分失敗し続けた（再開できない）",
                    failure=True,
                    info=info,
                )
        return "continue"

    def _track_send_failure(self, now: float, failed: bool) -> None:
        if failed:
            self._failure_continues(now, "send", "オーケストレーターへの送信", SEND_FAILED, show_reason=False)
        else:
            self._failure_ended("send")

    def _settle_wake(self, ident: str, result: WakeResult, attempt: WakeAttempt) -> None:
        if result == WakeResult.ACCEPTED:
            self._accept_wake(attempt)
        del self.state.wake_attempts[ident]
        self._save()

    def _accept_wake(self, attempt: WakeAttempt) -> None:
        st = self.state
        now = attempt["at"]
        delivered = set(attempt["items"])
        self._apply_kept([item for item in st.pending if item["id"] in delivered], now)
        st.pending = [item for item in st.pending if item["id"] not in delivered]
        for key in attempt["periodic"]:
            st.periodic_sent[key] = max(st.periodic_sent.get(key, now), now)
        for key, seq in attempt["load_seen"].items():
            if not st.load_seen or key in st.load_seen or now >= st.last_wake_at:
                st.load_seen = {key: max(st.load_seen.get(key, seq), seq)}
        st.last_wake_at = max(st.last_wake_at, now)
        if attempt["session"] == st.orchestrator:
            st.send_failed_since = None
            st.in_turn_retry_at = None
            if st.rotation_notice is not None and st.rotation_notice["predecessor"] == attempt["rotation"]:
                st.rotation_notice = None
            st.token_notice = st.token_notice or attempt["token_notice"]

    def _load_notice(self, lines: list[str]) -> dict[str, int] | None:
        """agents_serverが過大と判定した負荷区間を、他の契機で起こす伝言に1回だけ添える。

        判定は`service_load.Window`が持ち、スーパーバイザーは判定しない。負荷の告知だけでは起こさず、
        過大でない区間（正常、過大でない0イベント）、未計測の区間、世代交代は伝言に載せない。0イベントでも過大なら載せる。
        読むのは起こすときだけで、定期の読み取りを増やさない。
        配送が確定したときに返した読み位置を保存し、知らせなかった区間も含めて同じ区間を二度読まない。  pyfltr: allow-comment
        """
        sample = self.ops.read_service_load()
        if sample is None or not sample.windows:
            return None
        key = f"{sample.generation}:{sample.process}"
        st = self.state
        seen = max(st.load_seen.get(key, 0), *(attempt["load_seen"].get(key, 0) for attempt in st.wake_attempts.values()), 0)
        fresh = [row for row in sample.windows if row.sequence > seen]
        if not fresh:
            return None
        excessive = [row for row in fresh if row.exceeded_metrics()]
        if excessive:
            lines.append(
                f"- agents_serverの負荷が担当数・イベント数に見合わない区間が{len(excessive)}件あった。"
                f"最新: {progress_service_load.format_window(excessive[-1])}。作業と公開は止めない。原因を調べるならAWIにする。"
                f"詳細: atk run-script progress-check-detail -- --category service_load --generation {sample.generation}"
                f" --process {sample.process} --first {excessive[0].sequence} --last {excessive[-1].sequence}"
            )
        return {key: fresh[-1].sequence}


def _report(message: str) -> None:
    print(message, flush=True)

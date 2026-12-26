from __future__ import annotations

import contextlib
import pathlib
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeGuard

from agent_toolkit._atk import candidate_exclusions, launch_admission_port
from agent_toolkit._atk.loop import (
    judgment,
    merge_queue_worker,
    retention,
    scheduled_release,
    supervisor_limits,
    supervisor_payg,
    supervisor_records,
    supervisor_streaks,
)
from agent_toolkit._atk.loop.supervisor_lines import clock, kept_line
from agent_toolkit._atk.loop.supervisor_records import (
    FINISHING_REASON,
    HANDOFF_DISTRIBUTION,
    HANDOFF_REQUEST,
    HANDOFF_RETRY_SECONDS,
    KEPT_HEADING,
    LANE_REASON_HEADING,
    LAUNCH_TIMEOUT_SECONDS,
    Outcome,
    SessionInfo,
)
from agent_toolkit._atk.loop.supervisor_wakes import Wakes
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._atk.loop_state.orchestrator_identity import WORK_DIRECTORY
from agent_toolkit._atk.loop_state.service import LOGS_COMMAND
from agent_toolkit._common import session_launchers
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.stop_reasons import PAYG, SUBSCRIPTION, USAGE_LIMIT, ConnectionStop

FAILURE_LIMIT = 3
DISTRIBUTION_QUIET_SECONDS = 600
DISTRIBUTION_LIMIT_SECONDS = 1800
DISTRIBUTION_MIN_AGE_SECONDS = 7200
"""手元の取り込みは数分おきの塊で起きるのでQUIETで1回にまとめ、30〜60分おきの配布物更新による起動直後の連続交代はMIN_AGE（
120分）で抑える。 pyfltr: allow-comment(判断の理由)
"""
USAGE_LIMIT_WAIT_SECONDS = 1800
LABEL = session_launchers.SUPERVISOR_LABEL
LAUNCH = "launch"
LAUNCH_LABEL = "オーケストレーターの起動"
STOPS = "stops"
STOPS_LABEL = "オーケストレーター"

BOOT_PROMPT = "`agent-toolkit:process-loop`スキルを読み、その手順に従ってオーケストレーターとして動く。"
HANDOFF_HEADING = "## 前任からの引き継ぎ"
HANDOFF_FULL_BYTES = 8192
HANDOFF_EXCERPT_BYTES = 4096
"""2026年12月21日の記録49件（euryale 45件、circe 4件）は43件が8,192バイト以下で、最大は214,929バイトだった。
数KBの記録を切ると、残りを開く1応答の費用が省いた分を上回る。 pyfltr: allow-comment(判断の理由)
"""
_HANDOFF_HEADINGS_SHOWN = 40

CONTRACT = """# process-loopのオーケストレーターの作業契約

目的: WIの処理を選定から公開まで進め、ユーザーへ届く有益な完了と新しい知見を増やし、コストと無益な残存情報を減らす。
制約: ユーザーの時間・費用・計算資源。状態はレーンの登録・WIの所有・Gitに置き、セッションに持たない。
"""


DRAIN_SECTION = """## 終了待ち

この場所は新しい仕事を受け付けず、着手済みのWIを仕上げたら止まる。`agent-toolkit:process-loop`「終了待ち」に従う。
終了待ちを指定・解除できるのはユーザーだけである。
"""


def _handoff_text(note: str, text: str) -> tuple[str, str]:
    if len(text.strip().encode()) <= HANDOFF_FULL_BYTES:
        return f"次は`{note}`の全文なので、開き直さない。", text.strip()
    lines = text.splitlines()
    kept, size = 0, 0
    while size + len(lines[kept].encode()) + 1 <= HANDOFF_EXCERPT_BYTES:
        size += len(lines[kept].encode()) + 1
        kept += 1
    headings = [
        f"- {number}行目: {line[:120]}" for number, line in enumerate(lines, 1) if number > kept and line.startswith("#")
    ]
    omitted = headings[:_HANDOFF_HEADINGS_SHOWN]
    if rest := len(headings) - len(omitted):
        omitted.append(f"- ほか見出し{rest}件")
    guide = (
        f"`{note}`は長いため、冒頭の{kept}行だけを載せた。最初の判断の前に、{kept + 1}行目から、"
        "処理済みの伝言・未回収の担当・有効な指示と、これから扱う仕事の節を読む。"
    )
    index = "省いた節:\n" + "\n".join(omitted) if omitted else f"省いた部分に見出しはない。{kept + 1}行目から読む。"
    return guide, "\n".join([*lines[:kept], "", index])


class Handoffs(Wakes):
    _swept_at: float | None
    waiting: bool
    _unknown: bool
    _hold_until: float
    _refused_engines: set[str]

    if TYPE_CHECKING:

        def _query_launch(
            self, now: float, key: str, arguments: supervisor_records.OrchestratorArguments, replaces: str | None
        ) -> supervisor_records.Launch | None: ...

        def _withdraw_launch(self, now: float, key: str, reason: str) -> bool | None: ...

        def _record_failure(self, now: float, info: SessionInfo | None = None) -> bool: ...

        def _failed(self, now: float, detail: str, cause: str | None = None) -> Outcome: ...

    def _observe_distribution(self, now: float, distribution: str) -> None:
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

    def _orchestrator_started_at(self) -> float | None:
        st = self.state
        if not st.orchestrators or st.orchestrator is None:
            return None
        latest = st.orchestrators[-1]
        if latest.get("session_id") != st.orchestrator:
            return None
        started = latest.get("started_at")
        return float(started) if isinstance(started, (int, float)) else None

    def _distribution_settled(self, now: float) -> bool:
        st = self.state
        if st.distribution_first_at is None or st.distribution_changed_at is None:
            return False
        started_at = self._orchestrator_started_at()
        if started_at is not None and now - started_at < DISTRIBUTION_MIN_AGE_SECONDS:
            return False
        return (
            now - st.distribution_changed_at >= DISTRIBUTION_QUIET_SECONDS
            or now - st.distribution_first_at >= DISTRIBUTION_LIMIT_SECONDS
        )

    def _write_contract(self) -> pathlib.Path:
        contract = self.directory / "contract.md"
        text = CONTRACT
        if self.state.kept:
            rows = [kept_line(item) for item in self.state.kept]
            text += (
                f"\n{KEPT_HEADING}\n\n交代の後も従うユーザーの指示。"
                "同じ内容の規範が配布されたか、外す条件が成立したら、"
                "理由を付けて`atk wi process-loop tell --release`で外し、外した指示と理由を次の点検報告に書く。\n\n"
                + "\n".join(rows)
                + "\n"
            )
        text += "".join(f"\n{section}" for section in self._place_sections())
        with contextlib.suppress(OSError):
            if contract.read_text(encoding="utf-8") == text:
                return contract
        atomic_write(contract, text)
        return contract

    def _place_sections(self) -> list[str]:
        sections = [] if self.state.drain is None else [DRAIN_SECTION]
        try:
            reason = judgment.lane_reason(self.directory)
            line = None if reason is None else f"- {clock(reason['at'])}記録: {reason['text']}"
        except OSError as error:
            line = (
                f"- `judgment.json`を読めなかった（{error}）。"
                "内容が壊れているかは確かめられていないため、移さず上書きもせず、次の交代で読み直す。"
                "今の段取りが要る時は、この場所のレーンと利用枠から決め直す"
                "（`judgment lane-reason`は、`--part <名前>`を付けるとその部分だけを書き直し、"
                "省くと前任の段取りの全体を置き換える。読めない間は、どちらの書き方も拒否される）。"
            )
        except ValueError:
            path = self.directory / "judgment.json"
            line = (
                f"- `judgment.json`の内容が壊れていて読めない。`judgment lane-reason`（`--clear`を含む）も拒否されるため、"
                f"先に`{path}`を同じディレクトリの別名へ移して元の記録を残し、"
                "この場所のレーンと利用枠から段取りを決め直して`judgment lane-reason`で書き直す。"
            )
        if line is not None:
            sections.append(
                f"{LANE_REASON_HEADING}\n\n前任のオーケストレーターが`judgment lane-reason`で残した、この場所だけの段取り"
                "（レーンを増やさない理由、枠待ち、起動の順番など）。"
                "当てはまらなくなれば、その部分を`--part <名前>`で書き直すか、`--clear`を付けて消す。\n\n" + line + "\n"
            )
        return sections

    def _boot_prompt(self) -> str:
        sections = "".join(f"\n\n{section.rstrip()}" for section in self._place_sections())
        pending = self.state.pending_handoff
        if pending is None:
            return f"{BOOT_PROMPT}{sections}"
        note = pending.get("note")
        body = "引き継ぎの記録はない。起動時点の状態と元の記録から続ける。"
        if not note and (received := self._received_note()):
            body += f"前任が始める時に受け取った引き継ぎは`{received}`にある。前任が引き継いだ伝言が下に載る時だけ開く。"
        if note:
            try:
                body, text = _handoff_text(note, pathlib.Path(note).read_text(encoding="utf-8", errors="replace"))
            except OSError as error:
                text = f"引き継ぎの記録を読めなかった（{error}）。"
                body = ""
            body += (
                "新着の改善点は処置済みも含む受付（`atk run-script improvement-intake -- list`）と照合し、"
                f"未登録分だけをcaptureし、未処置分をdecideする。\n\n{text}"
            )
        origin = f"前任 {pending['predecessor']} から交代した（理由: {pending['reason']}）。"
        return f"{BOOT_PROMPT}{sections}\n\n{HANDOFF_HEADING}\n\n{origin}{body}\n"

    def _arguments(
        self, excluded: list[str] | None = None, payg: list[str] | None = None
    ) -> supervisor_records.OrchestratorArguments:
        contract = self._write_contract()
        arguments: supervisor_records.OrchestratorArguments = {
            "cwd": str(self.directory / WORK_DIRECTORY),
            "step": "orchestrate",
            "prompt": self._boot_prompt(),
            "whole_contract_path": str(contract),
            "label": LABEL,
            "claude_quota_override": FINISHING_REASON,
        }
        if excluded:
            arguments["excluded_engines"] = excluded
        if payg:
            arguments["payg_only_engines"] = payg
        return arguments

    def _admissions(self, now: float) -> Sequence[launch_admission_port.Admission] | None:
        try:
            self._end_wait_within_budget(now)
            return self.ops.admissions(now)
        except (OSError, ValueError, RuntimeError) as error:
            self._unknown = True
            print(f"WARNING process-loop: 起動できる候補を判定できない: {redact_secrets(str(error))}", flush=True)
            return None

    def _end_wait_within_budget(self, now: float) -> None:
        if self.state.budget_wait is None:
            return
        waits = [stop for stop in self.ops.connection_stops(now) if stop.waits and stop.engine == "claude"]
        if not waits or not supervisor_payg.available("claude", "orchestrate"):
            return
        self.ops.clear_connections("claude", {stop.connection for stop in waits}, now)
        self._record_stop(now, waits[-1]._replace(connection=SUBSCRIPTION, waits=False))

    def _record_stop(self, now: float, stop: ConnectionStop) -> None:
        self.ops.record_connection(stop)
        key = (stop.engine, stop.connection, stop.model, stop.effort, stop.waits)
        kept = self.ops.connection_stops(now)
        if not any((item.engine, item.connection, item.model, item.effort, item.waits) == key for item in kept):
            # 表へ書けない間に同じ失敗を続けないよう、このプロセスの中だけで待つ。 pyfltr: allow-comment(判断の理由)
            self._hold_until = now + USAGE_LIMIT_WAIT_SECONDS

    def _allowed(self, now: float, admissions: Sequence[launch_admission_port.Admission] | None) -> bool:
        """起動を待つ経路の全てで利用枠を取り直せるよう、止まった製品は、起動の可否を求めるここだけで記録する。
        会話が動く間は判定しない点検もあるため、次に判定するまで残す。 pyfltr: allow-comment(判断の理由)
        """
        allowed = now >= self._hold_until and (admissions is None or any(item.reason is None for item in admissions))
        if allowed:
            self._refused_engines = set()
        elif admissions is not None:
            self._refused_engines = {item.candidate[0] for item in admissions if item.reason is not None}
        return allowed

    def _held(self, now: float, admissions: Sequence[launch_admission_port.Admission] | None) -> bool:
        st = self.state
        if self._allowed(now, admissions):
            return False
        self.waiting = True
        refused = [item for item in admissions or () if item.reason is not None]
        engines = sorted({item.candidate[0] for item in refused})
        if not refused or engines == st.launch_wait_engines:
            return True
        st.launch_wait_engines = engines
        reasons = supervisor_limits.refusals(refused)
        supervisor_records.record_exhaustion(st, now, reasons)
        self._save()
        release = supervisor_limits.release(refused)
        expected = "" if release is None else f"（最も早い解除の見込み {clock(release)}）"
        print(
            f"利用上限・残高不足で使える候補が無い。どれかの理由が消えるまで{expected}後任を起動せずに待つ"
            f"（同じ組の間は記録しない）。理由: {'; '.join(reasons)}",
            flush=True,
        )
        return True

    def _record_refusal(self, now: float, launch: supervisor_records.Launch, rejected: set[str], payg: Iterable[str]) -> None:
        retry = now + USAGE_LIMIT_WAIT_SECONDS
        releases = supervisor_records.launch_releases(launch, rejected, now, USAGE_LIMIT_WAIT_SECONDS)
        limit = supervisor_records.claude_launch_limit(launch)
        scoped = candidate_exclusions.MODEL_SCOPED_QUOTA_ENGINES
        for engine in sorted(rejected - scoped):
            reason = f"{USAGE_LIMIT}:{limit}" if engine == "claude" and limit else USAGE_LIMIT
            self._record_stop(now, ConnectionStop(engine, SUBSCRIPTION, reason, releases[engine], now))
        for item in supervisor_records.launch_exclusions(launch):
            if item.quota and item.engine in rejected & scoped and item.model is not None:
                until = releases[item.engine]
                self._record_stop(
                    now, ConnectionStop(item.engine, SUBSCRIPTION, USAGE_LIMIT, until, now, item.model, item.effort)
                )
        tried = {engine for engine in rejected - scoped if supervisor_payg.available(engine, "orchestrate")}
        for engine in sorted(tried.union(payg)):
            self._record_stop(now, ConnectionStop(engine, PAYG, USAGE_LIMIT, retry, now))
        # 判定が起動できると答えた候補も断られたため、同じ候補だけを間隔を空けて試し直す。 pyfltr: allow-comment(判断の理由)
        for _connection in (SUBSCRIPTION, PAYG):
            for item in self._admissions(now) or ():
                engine, model, effort = item.candidate
                if item.reason is not None:
                    continue
                stop = ConnectionStop(engine, SUBSCRIPTION, "起動を断られた", retry, now, model, effort)
                metered = ConnectionStop(engine, PAYG, "接続での起動を断られた", retry, now)
                self._record_stop(now, metered if item.payment == "only" else stop)

    def _choices(self, now: float, admissions: Sequence[launch_admission_port.Admission] | None) -> tuple[list[str], list[str]]:
        stops = self.ops.connection_stops(now)
        payg = supervisor_payg.usable(stops)
        skipped = supervisor_payg.engine_stops(stops, SUBSCRIPTION).keys() - set(payg)
        if admissions is not None:
            admitted = {item.candidate[0] for item in admissions if item.reason is None}
            refused = {item.candidate[0] for item in admissions} - admitted
            skipped |= supervisor_payg.engine_stops(stops, PAYG).keys() & refused
        return sorted(skipped), payg

    def _launch(self, now: float, replaces: str | None = None) -> tuple[supervisor_records.Launch | None, Outcome | None]:
        """照会できない間は成否が分からないため、番号を進めずに次の点検で同じ要求を照会する（進めると二重に起動
        しうる）。 pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        key = f"orchestrator:{st.launch_attempt}"
        requested = st.launch_payg is not None and st.launch_payg["attempt"] == st.launch_attempt
        admissions = self._admissions(now)
        if not requested and self._held(now, admissions):
            return None, None
        skipped, payg = self._choices(now, admissions)
        supervisor_payg.record_request(st, payg)
        self._save()
        launch = self._query_launch(now, key, self._arguments(skipped, payg), replaces)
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
            return launch, None
        quota, rejected = supervisor_records.launch_quota(launch, skipped)
        if quota:
            self._failure_ended(LAUNCH)
            st.launch_attempt += 1
            st.launch_since = None
            self._save()
            self._record_refusal(now, launch, rejected, payg)
            admissions = self._admissions(now)
            if admissions is None or any(item.reason is None for item in admissions):
                self._hold_until = now + USAGE_LIMIT_WAIT_SECONDS
            self._held(now, admissions)
            return None, None
        if launch.state != "failed":
            if st.launch_since is None:
                st.launch_since = now
                self._save()
            reason = f"起動を{LAUNCH_TIMEOUT_SECONDS}秒以内に引き受けるプロセスがなかった"
            # 引き受けた後の起動は、必ず成功か失敗で終わるため待つ。取り下げずに次を始めると2つ動く。
            # pyfltr: allow-comment(判断の理由)
            if now - st.launch_since < LAUNCH_TIMEOUT_SECONDS or not self._withdraw_launch(now, key, reason):
                return None, None
            launch = supervisor_records.Launch("failed", detail=reason)
        st.launch_attempt += 1
        st.launch_since = None
        self._failure_continues(
            now,
            LAUNCH,
            LAUNCH_LABEL,
            supervisor_records.launch_failure_reason(launch, skipped),
            launch.detail,
            hint="理由のエンジンを使えるかと、状態ディレクトリのagents-runner/runner.logとsteward.logを確かめる",
            stale_after=supervisor_streaks.LAUNCH_FAILURE_STALE_SECONDS,
            auth=supervisor_records.launch_failure_auth(launch, skipped),
        )
        if self._record_failure(now):
            return None, self._failed(now, f"オーケストレーターを起動できない（{launch.state}）: {launch.detail}")
        return None, None

    def _start(self, now: float, distribution: str) -> Outcome:
        launch, stopped = self._launch(now)
        if launch is not None:
            self._adopt(launch, now, distribution, "起動")
        return stopped or "continue"

    def _begin_handoff(
        self,
        now: float,
        distribution: str,
        reason: str,
        *,
        failure: bool = False,
        info: SessionInfo | None = None,
        kind: str = "",
    ) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        note = self._handoff_note()
        if not failure:
            self._failure_ended(STOPS)
        elif self._record_failure(now, info) and not supervisor_payg.drop_failing_engine(st, self.ops, now):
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
                auth=supervisor_records.stops_failure_auth(st),
            )
            return self._failed(now, f"オーケストレーターが{FAILURE_LIMIT}回止まった。最後: {reason}", cause)
        self._record_handoff(reason, note, kind)
        return self._continue_handoff(now, distribution)

    def _record_handoff(self, reason: str, note: str, kind: str = "") -> None:
        st = self.state
        assert st.orchestrator is not None
        st.handoff_suspended = st.handoff_retry_at = None
        st.pending_handoff = {"predecessor": st.orchestrator, "reason": reason, "note": note}
        if kind:
            st.pending_handoff["kind"] = kind
        self._save()

    def _handoff_note(self) -> str:
        return (self.state.handoff_suspended or {}).get("note") or self._requested_note()

    def _received_note(self) -> str:
        rows = self.state.orchestrators
        return str(rows[-1].get("note") or "") if rows else ""

    def _requested_now(self, request: Mapping[str, Any] | None) -> TypeGuard[Mapping[str, Any]]:
        st = self.state
        state = {"orchestrator": st.orchestrator, "orchestrators": st.orchestrators}
        return request is not None and orchestrator_identity.requested_by_current(request, state, self.directory.parent.parent)

    def _requested_note(self) -> str:
        request = self._read_request("handoff.json")
        if not self._requested_now(request):
            return ""
        return str(request.get("note") or "")

    def _continue_handoff(self, now: float, distribution: str) -> Outcome:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        attempt = st.launch_attempt
        launch, stopped = self._launch(now, pending["predecessor"])
        if launch is None:
            if (
                stopped is None
                and (st.launch_attempt != attempt or self.waiting)
                and pending.get("kind") in (HANDOFF_REQUEST, HANDOFF_DISTRIBUTION)
            ):
                return self._suspend_handoff(now, pending)
            self._save()
            return stopped or "continue"
        st.pending_handoff = None
        self._adopt(launch, now, distribution, pending["reason"], pending)
        return "continue"

    def _suspend_handoff(self, now: float, pending: dict[str, str]) -> Outcome:
        st = self.state
        st.handoff_suspended = {key: value for key, value in pending.items() if key in ("reason", "note", "kind")}
        st.handoff_retry_at = now + HANDOFF_RETRY_SECONDS
        st.pending_handoff = st.launch_wait_engines = None
        self.waiting = False
        self._save()
        print(
            "WARNING process-loop: "
            f"後任の起動が成立しない。前任 {pending['predecessor']} へ配送を戻し、{clock(st.handoff_retry_at)}以降の"
            f"ターンの区切りで交代（理由: {pending['reason']}）を試し直す",
            flush=True,
        )
        return "continue"

    def _adopt(
        self,
        launch: supervisor_records.Launch,
        now: float,
        distribution: str,
        reason: str,
        pending: Mapping[str, str] | None = None,
    ) -> None:
        st = self.state
        received = "" if pending is None else pending["note"] or self._received_note()
        session_id = launch.session_id
        assert session_id is not None
        if session_id not in self.orchestrator_sessions():
            self._claim_early_end(session_id)
        for wake in st.wake_attempts.values():
            wake["idle_since"], wake["token_notice"] = None, False
        # 前の会話へ渡した先行適用の一覧は、後任の依頼に載せた一覧より古いことがある。
        # pyfltr: allow-comment(判断の理由)
        self._accepted_policies = None
        self._refused_engines = set()
        st.orchestrator = session_id
        st.generation += 1
        st.distribution = distribution
        st.distribution_seen = st.distribution_first_at = st.distribution_changed_at = None
        st.distribution_update_status = None
        st.token_notice = False
        st.undelivered, st.undelivered_at = 0, None
        st.last_wake_at = now
        if st.cutoff_delivered is None:
            st.cutoff_delivered = now
        st.last_decision_at = now
        st.quota_seen = {}
        if st.periodic_origin is None:
            st.periodic_origin = now
        st.orchestrators.append(
            {
                "generation": st.generation,
                "session_id": session_id,
                "conversation_id": launch.conversation_id,
                "started_at": now,
                "reason": reason,
                "predecessor": None if pending is None else pending["predecessor"],
                "note": received,
            }
        )
        request = self._read_request("handoff.json")
        if request is not None and (request.get("conversation_id") is None or not self._requested_now(request)):
            # 会話を書かない前のバージョンの求めを残すと、担当のIDが同じ後任の求めと見分けられない。
            # pyfltr: allow-comment(判断の理由)
            (self.directory / "handoff.json").unlink(missing_ok=True)
        self._save()

    def _housekeep(self, now: float) -> None:
        loop = self.directory.parent
        if self._swept_at is not None and now - self._swept_at < retention.SWEEP_INTERVAL_SECONDS:
            return
        self._swept_at = now
        removed = retention.sweep(loop, now, self._kept_files(), self.ops.registered_lanes(), _report)
        if removed:
            print(f"保持期間を過ぎたprocess-loopの記録を{len(removed)}件消した", flush=True)
        self._prune_orchestrators(now)

    def _kept_files(self) -> list[pathlib.Path]:
        st = self.state
        kept = [pathlib.Path(str(item[key])) for item in st.pending for key in ("body", "notices") if item.get(key)]
        if st.pending_handoff and (note := st.pending_handoff.get("note")):
            kept.append(pathlib.Path(note))
        if received := self._received_note():
            kept.append(pathlib.Path(received))
        kept += scheduled_release.open_records(self.directory)
        kept += merge_queue_worker.open_records(self.directory)
        handoffs = self.directory / "handoffs"
        recent = orchestrator_identity.generations({"orchestrators": st.orchestrators[-2:]}, self.directory.parent.parent)
        kept += [handoffs / f"{name}.md" for row, names in recent for name in (row["session_id"], *names)]
        return kept

    def _prune_orchestrators(self, now: float) -> None:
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


def _report(message: str) -> None:
    print(message, flush=True)

"""スーパーバイザーによるオーケストレーターの起動・交代・配布更新観測・後始末。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import json
import pathlib
from typing import TYPE_CHECKING

from agent_toolkit._atk import candidate_exclusions, config_resolution, config_stage_models
from agent_toolkit._atk.loop import (
    judgment,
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
    LATE_LAUNCH_INTERVAL_SECONDS,
    LATE_LAUNCH_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
    Outcome,
    SessionInfo,
)
from agent_toolkit._atk.loop.supervisor_wakes import Wakes
from agent_toolkit._atk.loop_state.orchestrator_identity import WORK_DIRECTORY
from agent_toolkit._atk.loop_state.service import LOGS_COMMAND
from agent_toolkit._common.atomic_file import atomic_write

FAILURE_LIMIT = 3
"""`FAILURE_WINDOW_SECONDS`内にこの回数止まったら、起こし直しを`FAILURE_PAUSE_SECONDS`休む。  pyfltr: allow-comment"""
DISTRIBUTION_QUIET_SECONDS = 600
DISTRIBUTION_LIMIT_SECONDS = 1800
DISTRIBUTION_MIN_AGE_SECONDS = 7200
"""配布物の更新による交代は、現世代の起動からMIN_AGE以上たち、最後の変化からQUIETたつか最初の不一致からLIMITたった後のturnの区切りで行う。

手元の統合は数分おきの塊で起きるのでQUIETで1回にまとめ、30〜60分おきの配布物更新による起動直後の連続交代はMIN_AGE（120分）で抑える。
変化が続いても修正が届くまでの遅れはLIMITで抑える。
pyfltr: allow-comment
"""
USAGE_LIMIT_WAIT_SECONDS = 1800
"""利用上限・残高不足の解除予定時刻が取れない時に、待つか、拒否されたengineを外しておく間隔。  pyfltr: allow-comment"""
LABEL = "オーケストレーター"
LAUNCH = "launch"
LAUNCH_LABEL = "オーケストレーターの起動"
WAKE_RELEASE = "wake_release"
CHILDREN = "children"
STOPS = "stops"
STOPS_LABEL = "オーケストレーター"

BOOT_PROMPT = "`agent-toolkit:process-loop`スキルを読み、その手順に従ってオーケストレーターとして動く。"
HANDOFF_HEADING = "## 前任からの引き継ぎ"
HANDOFF_FULL_BYTES = 8192
HANDOFF_EXCERPT_BYTES = 4096
"""引き継ぎの全文を載せる上限と、超えた時に載せる冒頭の大きさ。  pyfltr: allow-comment

2026年12月21日の記録49件（euryale 45件、circe 4件）は43件が8,192バイト以下で、最大は214,929バイトだった。
数KBの記録を切ると、残りを開く1応答の費用が省いた分を上回る。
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
    """起動の依頼に載せる案内と引き継ぎの本文。長い記録は冒頭と、省いた節の見出しと行番号にする。  pyfltr: allow-comment"""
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
    """オーケストレーターの起動・交代・配布更新観測・後始末。`Supervisor`が継承する。  pyfltr: allow-comment"""

    state_dir: pathlib.Path | None
    _legacy_done: bool
    _swept_at: float | None

    if TYPE_CHECKING:

        def _excluded_engines(self, now: float) -> list[str]: ...

        def _query_launch(
            self, now: float, key: str, arguments: supervisor_records.OrchestratorArguments | None
        ) -> supervisor_records.Launch | None: ...

        def _record_failure(self, now: float, info: SessionInfo | None = None) -> bool: ...

        def _failed(self, now: float, detail: str, cause: str | None = None) -> Outcome: ...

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
        """契約を、固定の目的・制約と、届けた続けて守る指示と、その場所の段取りから書く。  pyfltr: allow-comment"""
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
        """この場所の終了待ちと、前任が残した段取りの節。  pyfltr: allow-comment"""
        sections = [] if self.state.drain is None else [DRAIN_SECTION]
        try:
            reason = judgment.lane_reason(self.directory)
            line = None if reason is None else f"- {clock(reason['at'])}記録: {reason['text']}"
        except OSError as error:
            line = (
                f"- `judgment.json`を読めなかった（{error}）。"
                "内容が壊れているかは確かめられていないため、移さず上書きもせず、次の交代で読み直す。"
                "今の段取りが要る時は、この場所のレーンと利用枠から決め直す"
                "（`judgment lane-reason`で書くと前任の段取りは置き換わる）。"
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
                "（レーンを増やさない理由、枠待ち、起動の順番など）。当てはまらなくなれば書き直すか`--clear`で消す。\n\n"
                + line
                + "\n"
            )
        return sections

    def _boot_prompt(self) -> str:
        """起動の依頼。交代では、前任の引き継ぎを載せて開き直しを減らす。  pyfltr: allow-comment

        この場所の終了待ちと段取りも載せる。
        起動の本文は、契約に有効なユーザーの指示があるとその節だけを届ける（`launch_requests.whole_contract_reference`）。
        起動時点の状態は、受け付けさせる時に`Operations.start`の実装が足す（`boot_state.py`）。
        """
        sections = "".join(f"\n\n{section.rstrip()}" for section in self._place_sections())
        pending = self.state.pending_handoff
        if pending is None:
            return f"{BOOT_PROMPT}{sections}"
        note = pending.get("note")
        body = "引き継ぎの記録はない。起動時点の状態と元の記録から続ける。"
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
            "mode": "delegate",
            "model_type": "orchestrate",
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

    def _stage_candidates(self, now: float, filtered: list[str] | None = None) -> list[str]:
        """利用状況と同じ工程の行から、呼出元で外していない候補を読む。  pyfltr: allow-comment"""
        excluded = {engine for engine, until in self.state.rejected_engines.items() if until > now}
        value, _ = config_resolution.stage_model_candidates("orchestrate", filtered=filtered)
        return [raw for raw in value.split(",") if config_stage_models.parse_stage_model(raw)[0] not in excluded]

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
            if "claude" in rejected:
                st.claude_rejection = {"at": now, "limit_type": supervisor_records.claude_launch_limit(launch)}
            supervisor_payg.record_launch(st, {*rejected, *payg}, now + USAGE_LIMIT_WAIT_SECONDS)
            payg_retry = [now + USAGE_LIMIT_WAIT_SECONDS] if payg else []
            st.launch_wait_until = min(
                [*st.rejected_engines.values(), *releases.values(), *payg_retry], default=now + USAGE_LIMIT_WAIT_SECONDS
            )
            st.launch_attempt += 1
            st.launch_since = None
            engines = sorted(st.rejected_engines)
            filtered: list[str] = []
            diagnosis = ""
            st.launch_wait_candidates = None
            if supervisor_records.caller_exclusions_only(launch, skipped):
                try:
                    st.launch_wait_candidates = self._stage_candidates(now, filtered)
                except OSError, ValueError:
                    st.launch_wait_candidates = []
                    diagnosis = "。orchestrate工程の候補を確認できない"
                else:
                    removed = [
                        candidate
                        for candidate in filtered
                        if config_stage_models.parse_stage_model(candidate)[0] not in skipped
                    ]
                    if removed:
                        diagnosis = "。orchestrate工程で利用できる接続がない設定候補: " + ", ".join(removed)
                    elif not st.launch_wait_candidates:
                        diagnosis = "。orchestrate工程に外していない候補がない"
                    else:
                        diagnosis = "。orchestrate工程に候補あり（起動側では理由を取得できない）"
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
                    f"起動を試し直す（同じ組の間は記録しない）。理由: {reasons or '不明'}{diagnosis}",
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
            st.abandoned[key] = now
        st.launch_attempt += 1
        st.launch_since = None
        self._failure_continues(
            now,
            LAUNCH,
            LAUNCH_LABEL,
            supervisor_records.launch_failure_reason(launch, skipped),
            launch.detail,
            hint="理由のengineを使えるかと、状態ディレクトリのagents-runner/runner.logとsteward.logを確かめる",
            stale_after=supervisor_streaks.LAUNCH_FAILURE_STALE_SECONDS,
            auth=supervisor_records.launch_failure_auth(launch, skipped),
        )
        if self._record_failure(now):
            return None, self._failed(now, f"オーケストレーターを起動できない（{launch.state}）: {launch.detail}")
        return None, None

    def _reap_abandoned(self, now: float) -> None:
        """失敗とみなした起動のオーケストレーターが後から現れたら止める。  pyfltr: allow-comment

        オーケストレーターは常に1つにする。
        見限ってから`LATE_LAUNCH_SECONDS`を過ぎた鍵は、点検のたびではなく、`LATE_LAUNCH_INTERVAL_SECONDS`ごとに1件ずつ順に照会する。
        確定しない起動が増えるたびに、`atk`の起動が増え続けるためである。
        照会をやめると、確定しないまま動く会話を見失い、オーケストレーターが2つになる。
        """
        st = self.state
        late = [key for key, since in st.abandoned.items() if now - since >= LATE_LAUNCH_SECONDS]
        turn = late[0] if late and now - st.abandoned_checked >= LATE_LAUNCH_INTERVAL_SECONDS else None
        kept = dict(st.abandoned)
        for key, since in st.abandoned.items():
            if key in late and key != turn:
                continue
            launch = self._query_launch(now, key, self._arguments() if st.drain is None else None)
            del kept[key]
            if launch is not None and launch.state == "started" and launch.session_id:
                if launch.session_id != st.orchestrator:
                    self._discard(launch.session_id)
            elif launch is None or launch.state != "failed":
                kept[key] = since
        if turn is not None or kept != st.abandoned:
            st.abandoned = kept
            st.abandoned_checked = now if turn is not None else st.abandoned_checked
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
        failure: bool = False,
        info: SessionInfo | None = None,
        kind: str = "",
    ) -> Outcome:
        """交代を決める。`kind`は、後任の起動が成立しない間に前任へ配送を戻せる交代の種類。  pyfltr: allow-comment

        前任が書いた引き継ぎは、交代の理由によらず後任へ渡すため、ここで読む。
        """
        st = self.state
        assert st.orchestrator is not None
        note = self._handoff_note()
        if not failure:
            self._failure_ended(STOPS)
        elif self._record_failure(now, info) and not supervisor_payg.drop_failing_engine(st, now):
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
                auth=supervisor_records.stops_failure_auth(st),
            )
            return self._failed(now, f"オーケストレーターが{FAILURE_LIMIT}回止まった。最後: {reason}", cause)
        self._record_handoff(reason, note, kind)
        return self._continue_handoff(now, distribution)

    def _record_handoff(self, reason: str, note: str, kind: str = "") -> None:
        """交代を記録する。後任は、続く点検か次の起動の点検が立てる。  pyfltr: allow-comment"""
        st = self.state
        assert st.orchestrator is not None
        st.handoff_suspended = st.handoff_retry_at = None
        st.pending_handoff = {"predecessor": st.orchestrator, "reason": reason, "note": note}
        if kind:
            st.pending_handoff["kind"] = kind
        if st.wake_attempts:
            # 前任が残る伝言で動き出すと、後任と同時に書き込む。  # pyfltr: allow-comment
            st.pending_handoff["release"] = "waiting"
        self._save()

    def _handoff_note(self) -> str:
        return (self.state.handoff_suspended or {}).get("note") or self._requested_note()

    def _requested_note(self) -> str:
        """今のオーケストレーターが`handoff.json`に残した引き継ぎの所在。なければ空。  pyfltr: allow-comment"""
        request = self._read_request("handoff.json")
        if request is None or request.get("session_id") != self.state.orchestrator:
            return ""
        return str(request.get("note") or "")

    def _continue_handoff(self, now: float, distribution: str) -> Outcome:
        st = self.state
        pending = st.pending_handoff
        assert pending is not None
        if pending.get("release") == "waiting":
            if not self.ops.release_predecessor(pending["predecessor"]):
                self._failure_continues(
                    now,
                    WAKE_RELEASE,
                    "前任オーケストレーターの破棄",
                    "破棄できたか確かめられない",
                    pending["predecessor"],
                    notify_user=False,
                    hint="次の点検で破棄し直す。後任はまだ起動しない",
                )
                return "continue"
            pending["release"] = "done"
            self._save()
        self._failure_ended(WAKE_RELEASE)
        # 前任に渡らなかった項目は後任へ、渡った項目は交代の知らせへ分ける。  # pyfltr: allow-comment
        self._settle_wakes(now)
        if st.wake_attempts:
            return "continue"
        # 後任は会話を引き継がずに新しく起動する。  # pyfltr: allow-comment
        # 状態はレーンの登録・WI・Gitにあり、所有はスーパーバイザーの会話IDにあるため。  # pyfltr: allow-comment
        attempt = st.launch_attempt
        session, stopped = self._launch(now)
        if session is None:
            if (
                stopped is None
                and st.launch_attempt != attempt
                and pending.get("kind") in (HANDOFF_REQUEST, HANDOFF_DISTRIBUTION)
            ):
                return self._suspend_handoff(now, pending)
            self._save()
            return stopped or "continue"
        # 前任が処置しなかった伝言を後任が特定できるよう、最後のturnの伝言のIDと本文の所在を渡す。  # pyfltr: allow-comment
        st.rotation_notice = dict(pending)
        if st.turn_items:
            st.rotation_notice["delivered"] = "、".join(
                item["inline"].removeprefix("- ").replace("\n", "\n    ")
                if "inline" in item
                else f"[{item['id']}]" + (f"（本文: {item['body']}）" if item.get("body") else "")
                for item in st.turn_items
            )
        st.turn_items = []
        st.pending_handoff = None
        self._adopt(session, now, distribution, reason=pending["reason"], predecessor=pending["predecessor"])
        if pending.get("release") != "done":
            self.ops.stop(pending["predecessor"])
        return "continue"

    def _suspend_handoff(self, now: float, pending: dict[str, str]) -> Outcome:
        """後任の起動が成立しなかった。動ける前任へ配送を戻し、前任のturnの区切りで交代を試し直す。  pyfltr: allow-comment

        後任の起動が失敗し続ける間も、届いた伝言・担当の起動を前任が進めるため。
        オーケストレーターを1つに保つため、起動の結果が確定した（失敗か時間切れで放棄した）時だけ戻す。
        """
        st = self.state
        st.handoff_suspended = {key: value for key, value in pending.items() if key in ("reason", "note", "kind")}
        st.handoff_retry_at = now + HANDOFF_RETRY_SECONDS
        st.pending_handoff = None
        self._save()
        print(
            "WARNING process-loop: "
            f"後任の起動が成立しない。前任 {pending['predecessor']} へ配送を戻し、{clock(st.handoff_retry_at)}以降の"
            f"turnの区切りで交代（理由: {pending['reason']}）を試し直す",
            flush=True,
        )
        return "continue"

    def _adopt(self, session_id: str, now: float, distribution: str, *, reason: str, predecessor: str | None) -> None:
        st = self.state
        self._claim_early_end(session_id)
        if st.orchestrators:
            st.children_from = st.orchestrators[-1]["session_id"]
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
                "started_at": now,
                "reason": reason,
                "predecessor": predecessor,
            }
        )
        self._save()

    def _take_over_children(self, now: float) -> None:
        """前任が起動した担当の終了と通知を、スーパーバイザーの待機で受け取れるようにする。  pyfltr: allow-comment

        オーケストレーターがMCPで起動した担当は、その世代の会話が宛先になり、交代すると受け取る会話がなくなる。
        """
        st = self.state
        if st.children_from is None or st.orchestrator is None:
            return
        failure = self.ops.take_over_children(st.children_from)
        if failure is None:
            self._failure_ended(CHILDREN)
            st.children_from = None
            self._save()
            return
        self._failure_continues(now, CHILDREN, "前任オーケストレーターの担当の引き取り", "引き取れない", failure)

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
        kept += scheduled_release.open_records(self.directory)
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


def _report(message: str) -> None:
    print(message, flush=True)

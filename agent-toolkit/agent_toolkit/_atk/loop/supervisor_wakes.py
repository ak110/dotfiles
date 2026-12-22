"""スーパーバイザーの起こしの組み立て・送信・確証待ちの調停。  pyfltr: allow-comment"""

from __future__ import annotations

import re
import uuid
from collections.abc import Container
from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import intake_status, periodic, publication_scope
from agent_toolkit._atk.loop.orchestrator_identity import WORK_DIRECTORY
from agent_toolkit._atk.loop.supervisor_inbox import Inbox
from agent_toolkit._atk.loop.supervisor_lines import (
    clock,
    item_line,
    periodic_line,
    read_body,
    report_paths,
    unsorted_line,
)
from agent_toolkit._atk.loop.supervisor_records import (
    AUDIT_URGENT,
    DELIVERED,
    DELIVERY_DEADLINE_SECONDS,
    IN_TURN_RETRY_SECONDS,
    SEND_FAILED,
    SEND_FAILURE_LIMIT_SECONDS,
    Outcome,
    PendingItem,
    SessionInfo,
    WakeAttempt,
    WakeResult,
    deliverable,
)
from agent_toolkit._atk.wi import process_loop_release, provisional
from agent_toolkit._common import context_policy, progress_service_load

WAKE_RECEIPT = "wake_receipt"
_BLOCKED = re.compile(r"^[ \t]*(?:[-*][ \t]+)?続行できない区分:", re.MULTILINE)


def _urgent(item: PendingItem, reported: Container[str]) -> bool:
    """届いたらすぐに起こす項目か。  pyfltr: allow-comment

    急がないのは、正常に終わった担当、重要の印のない監査の結果、CI失敗の登録を除く定期の仕事の結果だけである。

    通知は委譲元の判断が要る事項に限る契約なので、終了と同じ回収で届いた通知も急ぐ。
    レーンの報告は通知で届くが、`atk lane report`が通知を保存できなければ終了の本文だけで届く。
    `reported`（通知で取り込み済みの報告のパス）にない報告を指す終了は、その報告として急ぐ。
    """
    if "audit" in item:
        return AUDIT_URGENT in item["audit"]
    if "periodic" in item:
        return bool(item.get("urgent"))
    if "status" not in item:
        return True
    body = read_body(item.get("body")) or ""
    return (
        item["status"] != "completed"
        or "notices" in item
        or "diagnostic" in item
        or _BLOCKED.search(body) is not None
        or any(path not in reported for path in report_paths(body))
    )


def _can_wait(item: PendingItem, now: float, reported: Container[str]) -> bool:
    """急がない項目で、まだ単独で起こす期限に達していないか。  pyfltr: allow-comment"""
    return now - float(item.get("queued_at", now)) < DELIVERY_DEADLINE_SECONDS and not _urgent(item, reported)


class Wakes(Inbox):
    """起こしの組み立て・送信・受理の照会。`Supervisor`が継承する。  pyfltr: allow-comment"""

    _accepted_policies: tuple[str, str] | None = None

    def _with_policies(self, text: str, attempt: WakeAttempt) -> str:
        if self.box is None:
            return text
        policies = provisional.orchestrator_notice(self.box, str(self.directory / WORK_DIRECTORY))
        if policies is None or self._accepted_policies == (attempt["session"], policies):
            return text
        attempt["policies"] = policies
        return f"{text}\n\n## AWIの先行適用（前の一覧を置き換える）\n{policies or 'なし'}"

    if TYPE_CHECKING:

        def _begin_handoff(
            self,
            now: float,
            distribution: str,
            reason: str,
            *,
            failure: bool = False,
            info: SessionInfo | None = None,
        ) -> Outcome: ...
        def _handoff_requested(self) -> bool: ...
        def _stalled_handoff(self, now: float, info: SessionInfo) -> float | None: ...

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

    def _release_finished_periodic_wakes(self) -> None:
        st = self.state
        changed = False
        for attempt in st.wake_attempts.values():
            if attempt["session"] == st.orchestrator and attempt["periodic"]:
                attempt["periodic"].clear()
                changed = True
        if changed:
            self._save()

    def _wake_receipt_expired(self, now: float) -> bool:
        return any(
            attempt["session"] == self.state.orchestrator and now - attempt["at"] >= SEND_FAILURE_LIMIT_SECONDS
            for attempt in self.state.wake_attempts.values()
        )

    def _reconcile_wakes(self, now: float) -> None:
        st = self.state
        for ident, attempt in list(st.wake_attempts.items()):
            if attempt["session"] != st.orchestrator:
                items = set(attempt["items"])
                for item in st.pending:
                    if item["id"] in items and item["id"].startswith(("end-", "notice-", "periodic-", "merge-wait-")):
                        item["unconfirmed_predecessor"] = attempt["session"]
                print(
                    f"退いたオーケストレーター宛ての確証待ちを打ち切る（宛先: {attempt['session']}、配送ID: {ident}、"
                    f"項目: {', '.join(attempt['items']) or 'なし'}、理由: 宛先が今のオーケストレーターと異なる）",
                    flush=True,
                )
                del st.wake_attempts[ident]
                self._drop_superseded()
                self._save()
                continue
            if ident == "legacy":
                continue
            result = self.ops.wake_status(attempt["session"], ident)
            if result == WakeResult.UNCONFIRMED and self._merge_wait_replay_due(attempt, now):
                result = self.ops.send_wake(attempt["session"], attempt["merge_wait_text"], ident)
                attempt["merge_wait_replayed"] = True
                self._save()
            if result != WakeResult.UNCONFIRMED:
                self._settle_wake(ident, result, attempt, now=now)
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
                hint="当該の宛先と配送IDの受理か、確定未配送の記録を次の点検で確認する。時刻やセッションの状態だけで新しい配送IDを発行しない",
            )
        else:
            self._failure_ended(WAKE_RECEIPT)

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
        # 急がない項目も、期限までは単独で起こさず、他の契機の伝言に添える。  # pyfltr: allow-comment
        # 起こすたびに会話全体を読み直すため、1件ずつ起こすより1回にまとめるほうが安い。  # pyfltr: allow-comment
        waiting = [item for item in items if _can_wait(item, now, st.reported)]
        shown: set[str] = set()
        lines = [item_line(item, shown) for item in items if "audit" not in item and item not in waiting]
        audits = [item_line(item) for item in items if "audit" in item]
        loud = any("audit" in item and not item.get("quiet") and item not in waiting for item in items)
        rotation = st.rotation_notice
        if rotation is not None and any(
            attempt["rotation"] == rotation["predecessor"] for attempt in st.wake_attempts.values()
        ):
            rotation = None
        cutoff, slot = process_loop_release.release_cutoff(now)
        cutoff_due = (
            st.drain is None
            and (st.cutoff_delivered or 0.0) < cutoff <= now
            and not any(attempt["cutoff"] == cutoff for attempt in st.wake_attempts.values())
        )
        if cutoff_due:
            cutoff_due = publication_scope.release_due_here()
        if cutoff_due:
            lines.append(
                f"- リリースの便（{clock(slot)}）の締切（{clock(cutoff)}）を過ぎた。"
                "agent-toolkit:process-wi/SKILL.md「公開の時機と単位（オーケストレーターの判断基準）」で、自動便は重ねない。"
            )
        due = self._due_jobs(now)
        sent_periodic: dict[str, float | None] = {}
        if due and (lines or loud or any(item.standalone for item in due)):
            for item in due:
                job, done = item.job, item.last
                sent_periodic[job.key] = done
                lines.append(periodic_line(job, done))
        tokens_over = context_policy.orchestrator_boundary_due(info.tokens, info.engine)
        load_seen = self._load_notice(lines) if lines or loud else None
        token_notice = (
            (bool(lines) or loud)
            and tokens_over
            and not st.token_notice
            and not any(
                attempt["session"] == st.orchestrator and attempt["token_notice"] for attempt in st.wake_attempts.values()
            )
        )
        if token_notice:
            limit = context_policy.orchestrator_boundary_tokens(info.engine)
            lines.append(
                f"- コンテキスト使用量が{int(info.tokens or 0)}で目安{limit}を超えた。"
                "作業の区切りで引き継ぎを書き、atk wi process-loop handoff --file <ファイル>で交代を求める。"
            )
        probe = (
            not lines
            and not loud
            and not any(deliverable(item) for item in waiting)
            and info.status is None
            and not any(attempt["session"] == st.orchestrator for attempt in st.wake_attempts.values())
        )
        if probe:
            lines.append("- 確認: 解放されたセッションが送信で再開できるかを確かめるために起こした。新しい契機は無い。")
        if not lines and not loud:
            return "continue"
        if rotation is not None:
            # 引き継ぎの全文は起動の依頼に載せたので、この行だけでは起こさない。  # pyfltr: allow-comment
            note = rotation.get("note") or "（無し）"
            if delivered := rotation.get("delivered"):
                lines.insert(
                    0,
                    f"- 前任の最後のturnへ届けた伝言: {delivered}。"
                    "このうち引き継ぎの処理済みの伝言IDに無いものは、前任が処置していないものとして本文を読んで処置する。",
                )
            lines.insert(
                0,
                f"- 交代: 前任 {rotation['predecessor']} から引き継いだ（理由: {rotation['reason']}）。"
                f"引き継ぎ（起動の依頼に載せた記録）: {note}",
            )
        elif (requested_at := self._stalled_handoff(now, info)) is not None:
            lines.insert(
                0,
                f"- 交代は未成立: {clock(requested_at)}に求めた交代は、"
                "このセッションのバックグラウンドの処理が残るため始まっていない。残る処理を止めるか結果を回収し、届いた伝言を処置してからturnを終える。"
                "引き継ぎを書き直す時は、atk wi process-loop handoffを実行し直す。",
            )
        elif (suspended := st.handoff_suspended) is not None:
            lines.insert(
                0,
                f"- 交代の保留: 後任の起動が成立しないため、交代（理由: {suspended['reason']}）を保留し、伝言を引き続き届ける。"
                "届いた伝言は後任へ回さずに処置し、処置した伝言IDを引き継ぎへ足す。交代はturnの区切りで試し直す。",
            )
        lines += [item_line(item, shown) for item in waiting if "audit" not in item] + audits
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
        delivered_jobs = {*sent_periodic, *(item["periodic"] for item in items if "periodic" in item)}
        if delivered_jobs & periodic.INTAKE_JOBS and (count := intake_status.unsorted_count()):
            lines.append(unsorted_line(count))
        text = f"[スーパーバイザーから {clock(now)}]\n" + "\n".join(lines)
        if in_turn:
            return self._steer(text, attempt)
        return self._send_wake(text, attempt, distribution, info)

    def _merge_wait_replay_due(self, attempt: WakeAttempt, now: float) -> bool:
        """受理の有無が不明な通知は、予約で重複を防げる同じ宛先・ID・本文で一度だけ再提出する。  pyfltr: allow-comment"""
        return (
            "merge_wait_text" in attempt
            and not attempt.get("merge_wait_replayed")
            and now - attempt["at"] >= IN_TURN_RETRY_SECONDS
            and self.state.pending_handoff is None
            and not (self.directory / "stop.json").exists()
            and not self._handoff_requested()
        )

    def _steer_merge_wait(self, now: float) -> Outcome:
        """進行中のturnには滞留の知らせだけを渡し、定期の仕事や公開の締切の時計を進めない。  pyfltr: allow-comment"""
        st = self.state
        assert st.orchestrator is not None
        held = st.held_wake_items()
        items = [item for item in st.pending if item.get("merge_wait") and item["id"] not in held]
        if not items:
            return "continue"
        attempt = WakeAttempt(
            session=st.orchestrator,
            items=[item["id"] for item in items],
            at=now,
            periodic={},
            rotation=None,
            cutoff=None,
            load_seen={},
            token_notice=False,
        )
        text = f"[スーパーバイザーから {clock(now)}]\n" + "\n".join(item_line(item) for item in items)
        return self._steer(text, attempt, merge_only=True)

    def _includes_merge_wait(self, attempt: WakeAttempt) -> bool:
        ids = set(attempt["items"])
        return any(item.get("merge_wait") and item["id"] in ids for item in self.state.pending)

    def _steer(self, text: str, attempt: WakeAttempt, *, merge_only: bool = False) -> Outcome:
        text = self._with_policies(text, attempt)
        now = attempt["at"]
        if self._includes_merge_wait(attempt):
            attempt["merge_wait_in_turn"] = "only" if merge_only else "mixed"
            ident = self._register_wake(attempt, text)
            self._save()
            result = self.ops.send_wake(attempt["session"], text, ident)
            self._track_send_failure(now, result == WakeResult.RETRY)
            if result != WakeResult.UNCONFIRMED:
                self._settle_wake(ident, result, attempt, now=now)
            return "continue"
        delivery = self.ops.send(attempt["session"], text)
        self._track_send_failure(now, delivery == SEND_FAILED)
        if delivery in DELIVERED:
            self._accept_wake(attempt, in_turn=True)
        else:
            self.state.in_turn_retry_at = now + IN_TURN_RETRY_SECONDS
            print(f"実行中のオーケストレーターへ伝言を届けられなかった（{delivery}）。送り直すかturnの区切りで送る", flush=True)
        self._save()
        return "continue"

    def _register_wake(self, attempt: WakeAttempt, text: str) -> str:
        if self._includes_merge_wait(attempt):
            attempt["merge_wait_text"] = text
        st = self.state
        st.wake_sequence += 1
        ident = f"{st.supervisor_id}-wake-{st.wake_sequence}-{uuid.uuid4().hex}"
        st.wake_attempts[ident] = attempt
        return ident

    def _send_wake(self, text: str, attempt: WakeAttempt, distribution: str, info: SessionInfo) -> Outcome:
        text = self._with_policies(text, attempt)
        st = self.state
        now = attempt["at"]
        ident = self._register_wake(attempt, text)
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
        self._settle_wake(ident, result, attempt, now=now)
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

    def _settle_wake(self, ident: str, result: WakeResult, attempt: WakeAttempt, *, now: float) -> None:
        merge_in_turn = attempt.get("merge_wait_in_turn")
        if result == WakeResult.ACCEPTED:
            self._accept_wake(attempt, in_turn=merge_in_turn is not None, record_wake_time=merge_in_turn != "only")
        elif merge_in_turn is not None:
            self.state.in_turn_retry_at = now + IN_TURN_RETRY_SECONDS
        del self.state.wake_attempts[ident]
        self._drop_superseded()
        self._save()

    def _accept_wake(self, attempt: WakeAttempt, *, in_turn: bool = False, record_wake_time: bool = True) -> None:
        """配送の確定を反映する。`in_turn`はturnの途中の送信で、それ以外の起こしは新しいturnを始める。  pyfltr: allow-comment"""
        st = self.state
        if "policies" in attempt:
            self._accepted_policies = (attempt["session"], attempt["policies"])
        now = attempt["at"]
        delivered = set(attempt["items"])
        accepted = [item for item in st.pending if item["id"] in delivered]
        self._apply_kept(accepted, now)
        for item in accepted:
            if item.get("periodic") == "queue" or item.get("merge_wait"):
                key = "merge_wait" if item.get("merge_wait") else "queue"
                st.delivered_queue[key] = item.get("queue_counts") or {}
        if attempt["cutoff"] is not None:
            st.cutoff_delivered = max(st.cutoff_delivered or 0.0, attempt["cutoff"])
        if (
            attempt["cutoff"] is not None
            or "publication" in attempt["periodic"]
            or any(not item.get("quiet") and item.get("periodic") not in {"queue", "report"} for item in accepted)
        ):
            st.last_decision_at = max(st.last_decision_at or now, now)
        elif attempt["periodic"] or any("periodic" in item for item in accepted):
            st.last_periodic_at = max(st.last_periodic_at or now, now)
        if attempt["session"] == st.orchestrator:
            received = [
                {"id": item["id"], **({"body": body} if (body := item.get("body")) else {"inline": item_line(item)})}
                for item in accepted
            ]
            st.turn_items = [*st.turn_items, *received] if in_turn else received
        st.pending = [item for item in st.pending if item["id"] not in delivered]
        for key in attempt["periodic"]:
            st.periodic_sent[key] = max(st.periodic_sent.get(key, now), now)
        for key, seq in attempt["load_seen"].items():
            if not st.load_seen or key in st.load_seen or now >= st.last_wake_at:
                st.load_seen = {key: max(st.load_seen.get(key, seq), seq)}
        if record_wake_time:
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

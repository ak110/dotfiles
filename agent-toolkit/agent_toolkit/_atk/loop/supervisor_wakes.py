"""スーパーバイザーの起こしの組み立てと、担当へ渡るまでの追跡。  pyfltr: allow-comment"""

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
    DELIVERY_DEADLINE_SECONDS,
    UNDELIVERED_LIMIT,
    VACANCY_SECONDS,
    WAKE_TIMEOUT_SECONDS,
    Delivery,
    Outcome,
    PendingItem,
    SessionInfo,
    WakeAttempt,
    deliverable,
)
from agent_toolkit._atk.wi import process_loop_release, provisional
from agent_toolkit._common import context_policy
from agent_toolkit._common.atomic_file import atomic_write

SEND = "send"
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
    """起こしの組み立てと配送。`Supervisor`が継承する。  pyfltr: allow-comment"""

    _accepted_policies: tuple[str, str] | None = None
    _vacancy_checked_at: float = float("-inf")

    def _with_policies(self, text: str, attempt: WakeAttempt) -> str:
        if self.box is None:
            return text
        policies = provisional.orchestrator_notice(self.box, str(self.directory / WORK_DIRECTORY))
        if policies is None or self._accepted_policies == (attempt["session"], policies):
            return text
        attempt["policies"] = policies
        return f"{text}\n\n## AWIの先行適用（前の一覧を置き換える）\n{policies or 'なし'}"

    if TYPE_CHECKING:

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
        stamps = [float(item["queued_at"]) for item in self.state.pending if deliverable(item) and "queued_at" in item]
        return bool(stamps) and now - min(stamps) >= DELIVERY_DEADLINE_SECONDS

    def _settle_wakes(self, now: float) -> None:
        """待っている伝言を担当のDBへ1回だけ足し、渡ったか渡らなかったかが決まったものを反映する。  pyfltr: allow-comment"""
        for ident, attempt in list(self.state.wake_attempts.items()):
            try:
                delivery = self.ops.deliver(attempt["session"], ident, attempt["text"])
            except OSError as error:
                self._failure_continues(
                    now, SEND, "オーケストレーターへの送信", type(error).__name__, str(error), show_reason=False
                )
                continue
            self._failure_ended(SEND)
            if delivery != Delivery.WAITING:
                self._settle_wake(ident, attempt, delivery, now)

    def _settle_wake(self, ident: str, attempt: WakeAttempt, delivery: Delivery, now: float) -> None:
        st = self.state
        if delivery == Delivery.ACCEPTED:
            st.undelivered, st.undelivered_at = 0, None
            self._accept_wake(attempt)
        else:
            # 確かめられない結果が続く会話も、伝言を受け取れないとみなす。  # pyfltr: allow-comment
            st.undelivered = UNDELIVERED_LIMIT if delivery == Delivery.GONE else st.undelivered + 1
            st.undelivered_at = now
            print(f"WARNING process-loop: 伝言を{attempt['session']}へ渡せなかった（{delivery}、配送ID: {ident}）", flush=True)
        if delivery == Delivery.UNCONFIRMED:
            # 知らせと交代の知らせは、繰り返しても害がないため残し、元の項目を直接示し続ける。  # pyfltr: allow-comment
            notices = {item["id"] for item in st.pending if "unconfirmed" in item}
            attempt["items"] = [item for item in attempt["items"] if item not in notices]
            if attempt["items"] or attempt["periodic"] or attempt["cutoff"] is not None:
                self._accept_wake(attempt)
                self._report_unconfirmed(ident, attempt, now)
        del st.wake_attempts[ident]
        self._drop_superseded()
        self._save()

    def _report_unconfirmed(self, ident: str, attempt: WakeAttempt, now: float) -> None:
        """送り直すと2回処理されうるため、処置の有無をオーケストレーターに確かめさせる。  pyfltr: allow-comment"""
        name = f"unconfirmed-{ident.rpartition('-')[2][:12]}"
        item: PendingItem = {
            "id": name,
            "session": attempt["session"],
            "unconfirmed": attempt["items"],
            "queued_at": now,
        }
        if attempt["text"] is not None:
            body = self.directory / "events" / f"{name}.md"
            body.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(body, attempt["text"])
            item["body"] = str(body)
        self.state.pending.append(item)

    def _wake_expired(self, now: float) -> bool:
        """動いていない会話が、伝言を受け取らないまま期限に達したか。  pyfltr: allow-comment"""
        expired = False
        for attempt in self.state.wake_attempts.values():
            if attempt["idle_since"] is None:
                attempt["idle_since"] = now
                self._save()
            expired |= now - attempt["idle_since"] >= WAKE_TIMEOUT_SECONDS
        return expired

    def _wake(self, now: float, info: SessionInfo, *, in_turn: bool = False) -> Outcome:
        """前の伝言が渡るまでは足さない。  pyfltr: allow-comment

        `in_turn`は会話が実行中（モデルのturnの途中か結果の保留中）の送信。
        """
        st = self.state
        assert st.orchestrator is not None
        if st.wake_attempts:
            return "continue"
        if not in_turn or info.result_held:
            self._offer_vacancy(now)
        items = list(st.pending)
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
        cutoff, slot = process_loop_release.release_cutoff(now)
        cutoff_due = st.drain is None and (st.cutoff_delivered or 0.0) < cutoff <= now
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
        token_notice = (bool(lines) or loud) and tokens_over and not st.token_notice
        if token_notice:
            limit = context_policy.orchestrator_boundary_tokens(info.engine)
            lines.append(
                f"- コンテキスト使用量が{int(info.tokens or 0)}で目安{limit}を超えた。"
                "作業の区切りで引き継ぎを書き、atk wi process-loop handoff --file <ファイル>で交代を求める。"
            )
        probe = not lines and not loud and not any(deliverable(item) for item in waiting) and info.status is None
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
            text=None,
            items=[item["id"] for item in items],
            at=now,
            periodic=sent_periodic,
            rotation=rotation["predecessor"] if rotation is not None else None,
            cutoff=cutoff if cutoff_due else None,
            token_notice=token_notice,
            in_turn=in_turn,
            idle_since=None,
        )
        delivered_jobs = {*sent_periodic, *(item["periodic"] for item in items if "periodic" in item)}
        if delivered_jobs & periodic.INTAKE_JOBS and (count := intake_status.unsorted_count()):
            lines.append(unsorted_line(count))
        text = f"[スーパーバイザーから {clock(now)}]\n" + "\n".join(lines)
        attempt["text"] = self._with_policies(text, attempt)
        # 足す前に保存し、途中で落ちても同じ配送IDで足し直して1行にする。  # pyfltr: allow-comment
        st.wake_sequence += 1
        st.wake_attempts[f"{st.supervisor_id}-wake-{st.wake_sequence}-{uuid.uuid4().hex}"] = attempt
        self._save()
        self._settle_wakes(now)
        return "continue"

    def _offer_vacancy(self, now: float) -> None:
        """満員で断られた担当を始められる空きがあれば、項目として残す。  pyfltr: allow-comment

        turnの途中で確かめると、届くまでの間に空きが他の会話へ渡るため、すぐに起こせる時だけ確かめる。
        """
        if now - self._vacancy_checked_at < VACANCY_SECONDS or any("vacancy" in item for item in self.state.pending):
            return
        self._vacancy_checked_at = now
        with self.ops.vacancy() as vacant:
            if vacant:
                self.state.pending.append({"id": f"vacancy-{int(now)}", "vacancy": True, "queued_at": now})
                self._save()

    def _accept_wake(self, attempt: WakeAttempt) -> None:
        """渡った伝言を反映する。turnの途中の送信でなければ、新しいturnが始まっている。  pyfltr: allow-comment"""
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
        received = [
            {"id": item["id"], **({"body": body} if (body := item.get("body")) else {"inline": item_line(item)})}
            for item in accepted
        ]
        st.turn_items = [*st.turn_items, *received] if attempt["in_turn"] else received
        st.pending = [item for item in st.pending if item["id"] not in delivered]
        for key in attempt["periodic"]:
            st.periodic_sent[key] = max(st.periodic_sent.get(key, now), now)
        st.last_wake_at = max(st.last_wake_at, now)
        if st.rotation_notice is not None and st.rotation_notice["predecessor"] == attempt["rotation"]:
            st.rotation_notice = None
        st.token_notice = st.token_notice or attempt["token_notice"]

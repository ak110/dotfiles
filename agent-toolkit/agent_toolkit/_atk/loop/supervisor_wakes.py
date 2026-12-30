from __future__ import annotations

import contextlib
import re
import sqlite3
import uuid
from typing import TYPE_CHECKING

from agent_toolkit._atk.loop import intake_status, periodic, scheduled_release
from agent_toolkit._atk.loop.failure_kinds import SEND, VACANCY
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
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.loop_state.orchestrator_identity import WORK_DIRECTORY
from agent_toolkit._atk.wi import provisional
from agent_toolkit._common import agents_replies, context_policy
from agent_toolkit._common.atomic_file import atomic_write

_BLOCKED = re.compile(r"^[ \t]*(?:[-*][ \t]+)?続行できない区分:", re.MULTILINE)


def _urgent(item: PendingItem) -> bool:
    """通知は委譲元の判断が要る事項に限る契約なので、終了と同じ回収で届いた通知も急ぐ。
    レーンの仕上がり（`報告:`の行）を示す終了は、回収と次の割り当てを待たせるため急ぐ。
    pyfltr: allow-comment(判断の理由)
    """
    if "audit" in item:
        return AUDIT_URGENT in item["audit"]
    if "periodic" in item:
        return bool(item.get("urgent"))
    if "intake_ready" in item or "expiring" in item:
        return False
    if "status" not in item:
        return True
    body = read_body(item.get("body")) or ""
    return (
        item["status"] != "completed"
        or "notices" in item
        or "diagnostic" in item
        or _BLOCKED.search(body) is not None
        or bool(report_paths(body))
    )


def _can_wait(item: PendingItem, now: float) -> bool:
    return now - float(item.get("queued_at", now)) < DELIVERY_DEADLINE_SECONDS and not _urgent(item)


def _cutoff_line(cutoff: float, slot: float, plans: list[scheduled_release.ReleasePlan]) -> str:
    prefix = (
        f"- リリースの便（{clock(slot)}）の締切（{clock(cutoff)}）を過ぎた。"
        "agent-toolkit:process-wi/SKILL.md「公開の時機と単位（オーケストレーターの判断基準）」に従い、"
    )
    try:
        auto, manual = scheduled_release.cutoff_repositories(plans)
    except OSError, ValueError, RuntimeError:
        auto, manual = [], []
    if auto and manual:
        return (
            f"{prefix}自動便の対象（{'、'.join(auto)}）は重ねて起動せず、"
            f"自分で判断するリポジトリ（{'、'.join(manual)}）はそれぞれ未リリース分とCI成功を確かめて"
            "リリースするか見送りかを決め、リポジトリごとの結果か見送りの理由を記録へ残す。"
        )
    if manual:
        return (
            f"{prefix}自分で判断するリポジトリ（{'、'.join(manual)}）はそれぞれ未リリース分とCI成功を確かめて"
            "リリースするか見送りかを決め、リポジトリごとの結果か見送りの理由を記録へ残す。"
        )
    if auto:
        return (
            f"{prefix}自動便の対象（{'、'.join(auto)}）は重ねて起動せず、記録から未処理の原因を確認する。"
            "ほかにこのホストで判断するリポジトリは無い。"
        )
    return (
        f"{prefix}自動便の対象リポジトリは重ねて起動せず、自分で判断するリポジトリはそれぞれ未リリース分とCI成功を確かめて"
        "リリースするか見送りかを決め、リポジトリごとの結果か見送りの理由を記録へ残す。"
    )


_VACANCY_ID = "vacancy-"


def _is_vacancy(ident: str) -> bool:
    return ident.startswith(_VACANCY_ID)


class Wakes(Inbox):
    _accepted_policies: tuple[str, str] | None = None
    _vacancy_checked_at: float = float("-inf")

    def _with_policies(self, text: str, attempt: WakeAttempt) -> str:
        if self.box is None:
            return text
        policies = provisional.orchestrator_notice(self.box, str(self.directory / WORK_DIRECTORY))
        if policies is None or self._accepted_policies == (attempt["session"], policies):
            return text
        attempt["policies"] = policies
        return f"{text}\n\n{agents_replies.POLICIES_HEADING}\n{policies or 'なし'}"

    if TYPE_CHECKING:

        def _stalled_handoff(self, now: float, info: SessionInfo) -> float | None: ...

    def _stamp_pending(self, now: float) -> None:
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
        failed = False
        for ident, attempt in list(self.state.wake_attempts.items()):
            try:
                delivery = self.ops.deliver(attempt["session"], ident, attempt["text"])
            except OSError as error:
                failed = True
                self._failure_continues(now, SEND, type(error).__name__, str(error))
                continue
            if delivery != Delivery.WAITING:
                self._settle_wake(ident, attempt, delivery, now)
        if not failed:
            self._failure_ended(SEND)

    def _settle_wake(self, ident: str, attempt: WakeAttempt, delivery: Delivery, now: float) -> None:
        st = self.state
        if delivery == Delivery.ACCEPTED:
            st.undelivered, st.undelivered_at = 0, None
            self._accept_wake(attempt)
        else:
            st.undelivered = UNDELIVERED_LIMIT if delivery == Delivery.GONE else st.undelivered + 1
            st.undelivered_at = now
            print(f"WARNING process-loop: 伝言を{attempt['session']}へ渡せなかった（{delivery}、配送ID: {ident}）", flush=True)
        if delivery == Delivery.UNCONFIRMED:
            # 知らせと交代の知らせは、繰り返しても害がないため残し、元の項目を直接示し続ける。
            # pyfltr: allow-comment(判断の理由)
            notices = {item["id"] for item in st.pending if "unconfirmed" in item}
            attempt["items"] = [item for item in attempt["items"] if item not in notices]
            if attempt["items"] or attempt["periodic"] or attempt["cutoff"] is not None:
                self._accept_wake(attempt)
                self._report_unconfirmed(ident, attempt, now)
        del st.wake_attempts[ident]
        self._drop_superseded()
        self._save()

    def _report_unconfirmed(self, ident: str, attempt: WakeAttempt, now: float) -> None:
        """送り直すと2回処理されうるため、処置の有無をオーケストレーターに確かめさせる。
        pyfltr: allow-comment(判断の理由)
        """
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
        expired = False
        for attempt in self.state.wake_attempts.values():
            if attempt["idle_since"] is None:
                attempt["idle_since"] = now
                self._save()
            expired |= now - attempt["idle_since"] >= WAKE_TIMEOUT_SECONDS
        return expired

    def _wake(self, now: float, info: SessionInfo) -> Outcome:
        st = self.state
        assert st.orchestrator is not None
        if st.wake_attempts:
            return "continue"
        if info.status != "running" or info.result_held:
            self._offer_vacancy(now)
        self._drop_settled_awis()
        items = list(st.pending)
        # 起こすたびに会話全体を読み直すため、1件ずつ起こすより1回にまとめるほうが安い。
        # pyfltr: allow-comment(判断の理由)
        waiting = [item for item in items if _can_wait(item, now)]
        shown: set[str] = set()
        lines = [item_line(item, shown) for item in items if "audit" not in item and item not in waiting]
        audits = [item_line(item) for item in items if "audit" in item]
        loud = any("audit" in item and not item.get("quiet") and item not in waiting for item in items)
        passed = scheduled_release.last_cutoff(now) if st.drain is None else None
        cutoff = None
        if passed and (st.cutoff_delivered or 0.0) < passed[0] and publication_scope.release_due_here():
            cutoff = passed[0]
            lines.append(_cutoff_line(*passed))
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
        if (requested_at := self._stalled_handoff(now, info)) is not None:
            lines.insert(
                0,
                f"- 交代は未成立: {clock(requested_at)}に求めた交代は、"
                "このセッションのバックグラウンドの処理が残るため始まっていない。残る処理を止めるか結果を回収し、届いた伝言を処置してからターンを終える。"
                "引き継ぎを書き直す時は、atk wi process-loop handoffを実行し直す。",
            )
        elif (suspended := st.handoff_suspended) is not None:
            lines.insert(
                0,
                f"- 交代の保留: 後任の起動が成立しないため、交代（理由: {suspended['reason']}）を保留し、伝言を引き続き届ける。"
                "届いた伝言は後任へ回さずに処置し、処置した伝言IDを引き継ぎへ足す。交代はターンの区切りで試し直す。",
            )
        lines += [item_line(item, shown) for item in waiting if "audit" not in item] + audits
        attempt = WakeAttempt(
            session=st.orchestrator,
            text=None,
            items=[item["id"] for item in items],
            at=now,
            periodic=sent_periodic,
            cutoff=cutoff,
            token_notice=token_notice,
            idle_since=None,
        )
        delivered_jobs = {*sent_periodic, *(item["periodic"] for item in items if "periodic" in item)}
        if delivered_jobs & periodic.INTAKE_JOBS and (count := intake_status.unsorted_count()):
            lines.append(unsorted_line(count))
        text = f"[スーパーバイザーから {clock(now)}]\n" + "\n".join(lines)
        attempt["text"] = self._with_policies(text, attempt)
        # 足す前に保存し、途中で落ちても同じ配送IDで足し直して1行にする。 pyfltr: allow-comment(判断の理由)
        st.wake_sequence += 1
        st.wake_attempts[f"{st.supervisor_id}-wake-{st.wake_sequence}-{uuid.uuid4().hex}"] = attempt
        self._save()
        self._settle_wakes(now)
        return "continue"

    def _offer_vacancy(self, now: float) -> None:
        """ターンの途中で確かめると、届くまでの間に空きが他の会話へ渡るため、すぐに起こせる時だけ確かめる。
        pyfltr: allow-comment(判断の理由)
        """
        if now - self._vacancy_checked_at < VACANCY_SECONDS or any("vacancy" in item for item in self.state.pending):
            return
        self._vacancy_checked_at = now
        try:
            with self.ops.vacancy() as vacant:
                if vacant:
                    self.state.pending.append({"id": f"{_VACANCY_ID}{int(now)}", "vacancy": True, "queued_at": now})
                    self._save()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            self._failure_continues(now, VACANCY, type(error).__name__, str(error))
        else:
            self._failure_ended(VACANCY)

    def _forget_declined_starts(self) -> None:
        """空きの知らせを受けたターンが正常に終わり、交代を始める前に呼ぶ。 pyfltr: allow-comment(判断の理由)"""
        if any("vacancy" in item or any(map(_is_vacancy, item.get("unconfirmed", ()))) for item in self.state.pending):
            return
        # 残っても後任に余分な控えが載るだけなので、失敗しても次の点検でやり直す。 pyfltr: allow-comment(判断の理由)
        with contextlib.suppress(OSError, ValueError, RuntimeError, sqlite3.Error):
            self.ops.forget_declined_starts()

    def _accept_wake(self, attempt: WakeAttempt) -> None:
        st = self.state
        if "policies" in attempt:
            self._accepted_policies = (attempt["session"], attempt["policies"])
        now = attempt["at"]
        delivered = set(attempt["items"])
        accepted = [item for item in st.pending if item["id"] in delivered]
        for item in accepted:
            if item.get("periodic") == "queue":
                st.delivered_queue["queue"] = item.get("queue_counts") or {}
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
        st.pending = [item for item in st.pending if item["id"] not in delivered]
        for key in attempt["periodic"]:
            st.periodic_sent[key] = max(st.periodic_sent.get(key, now), now)
        st.last_wake_at = max(st.last_wake_at, now)
        st.token_notice = st.token_notice or attempt["token_notice"]

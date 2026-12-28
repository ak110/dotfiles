from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from agent_toolkit._atk.loop.failure_kinds import AUDIT_QUERY, KINDS, LAUNCH, STATE, STOPS
from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_NOTICE_SECONDS, FailureStreak, Operations, SessionInfo, State
from agent_toolkit._common.diagnostic_redaction import redact_secrets

SAVE_INTERVAL_SECONDS = 60


def alive(key: str, streak: FailureStreak, now: float) -> bool:
    return now - float(streak.get("last", streak["since"])) <= KINDS[key].stale_after


class Outage(TypedDict):
    since: float
    proposal: str
    title: NotRequired[str]
    context: NotRequired[dict[str, Any]]
    uwi: NotRequired[str]


class FailureStreaks:
    ops: Operations
    state: State
    _outage: Outage | None = None
    _unsaved: bool = False
    _orchestrator_seen: tuple[str, SessionInfo] | None = None

    if TYPE_CHECKING:

        def _save(self) -> None: ...
        def _without_turn(self) -> bool: ...

    def _failure_continues(
        self,
        now: float,
        key: str,
        reason: str,
        detail: str = "",
        *,
        notify_user: bool = True,
        auth: Mapping[str, Any] | None = None,
    ) -> None:
        kind = KINDS[key]
        reason, detail = redact_secrets(reason), redact_secrets(detail)
        cause, first_step = kind.explain(reason, detail)
        streaks = self.state.failure_streaks
        streak: FailureStreak | None = streaks.get(key)
        # 理由が変わっても、間が空いても、成功した証拠にはならないため、数え続ける。 pyfltr: allow-comment(判断の理由)
        if streak is None:
            streak = streaks[key] = {"reason": reason, "since": now, "notified": False, "last": now}
            self._save()
        elif now - float(streak.get("last", streak["since"])) >= SAVE_INTERVAL_SECONDS:
            streak.update(last=now, reason=reason)
            self._save()
        since = float(streak["since"])
        if streak.get("notified") or now - since < FAILURE_NOTICE_SECONDS:
            return
        # 新しい操作の失敗が、届かない伝言のまま残らないよう、オーケストレーターに任せる操作だけを名指しする。
        # pyfltr: allow-comment(判断の理由)
        asks_user = "proposal" in streak or self._without_turn() or key != AUDIT_QUERY
        notify = notify_user and not any(
            other.get("notified")
            and alive(name, other, now)
            and ("proposal" in other or not asks_user)
            and (KINDS[name].halts or not kind.halts)
            for name, other in streaks.items()
            if name != key and name in KINDS
        )
        if not notify and streak.get("logged"):
            return
        minutes = int((now - since) // 60)
        if not streak.get("logged"):
            streak["logged"] = True
            print(
                "ERROR process-loop: "
                f"{kind.label}が{clock(since)}から{minutes}分失敗し続けている。{first_step}"
                f"最後の失敗: {reason}" + (f": {detail}" if detail else ""),
                flush=True,
            )
        if notify:
            if key == LAUNCH and not streak.get("distribution_checked"):
                recover = getattr(self.ops, "recover_distribution", None)
                if callable(recover):
                    try:
                        updated = recover(set(self.state.distribution_update_attempted))
                    except (Exception, SystemExit) as error:  # noqa: BLE001
                        print(
                            f"WARNING process-loop: 起動失敗時の配布物更新を確認できない: {redact_secrets(str(error))}",
                            flush=True,
                        )
                        updated = None
                    if updated is not None:
                        streak["distribution_checked"] = True
                        if (
                            updated.candidate
                            and updated.status in {"updated", "failed"}
                            and updated.candidate not in self.state.distribution_update_attempted
                        ):
                            self.state.distribution_update_attempted.append(updated.candidate)
                        self.state.distribution_update_status = {
                            "at": now,
                            "status": updated.status,
                            "candidate": updated.candidate,
                            "branch": updated.branch,
                            "reason": updated.reason,
                        }
                        print(
                            f"起動の失敗が続いたため自ホストの配布物更新を確認した（{updated.status}）: {updated.reason}",
                            flush=True,
                        )
                        if updated.status == "updated":
                            self._save()
                            return
                        streak["update"] = {"status": updated.status, "reason": updated.reason}
                        self._save()
            title = kind.title(minutes)
            ident = f"failure-{key}-{int(since * 1000)}"
            if asks_user:
                if "proposal" not in streak:
                    # 保存をやり直す時に本文が変わると、同じ提案の別の原稿として断られる。 pyfltr: allow-comment(判断の理由)
                    context = {
                        "kind": key,
                        "cause": f"{reason}: {detail}" if detail else reason,
                        "auth": auth,
                        "update": streak.get("update"),
                    }
                    streak.update(proposal=f"{self.state.supervisor_id}/{ident}", title=title, context=context)
                    self._save()
                context = streak.get("context") or {"kind": key, "cause": f"{reason}: {detail}" if detail else reason}
                try:
                    streak["uwi"] = self.ops.open_failure(str(streak["proposal"]), str(streak["title"]), context=context)
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        f"WARNING process-loop: 失敗のUWIを保存できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
            else:
                self.state.pending.append(
                    {
                        "id": ident,
                        "note": f"{title}。失敗の理由: {cause}。{first_step}現在も続いていれば対処する。",
                    }
                )
            streak["notified"] = True
        self._save()

    def _failure_ended(self, key: str) -> str | None:
        """ここで保存すると、呼び出し元がまだそろえていない値（起動の番号と採用した会話など）まで途中の組で残り、
        直後に落ちると二重に起動する。保存は呼び出し元の保存か、点検の終わりに任せる。 pyfltr: allow-comment(判断の理由)
        """
        streak = self.state.failure_streaks.pop(key, None)
        if streak is None:
            return None
        if "proposal" in streak:
            self.state.recovered_failures[streak["proposal"]] = streak.get("uwi")
        self._unsaved = True
        return streak.get("proposal")

    def _save_unsaved(self) -> None:
        if self._unsaved:
            self._save()

    def _reconcile_failure_questions(self, now: float) -> None:
        self._reconcile_stops(now)
        self._save_unsaved()
        for proposal in list(self.state.recovered_failures):
            self._close_recovered_failure(proposal)

    def _reconcile_stops(self, now: float) -> None:
        """止まらずに動き続けたことには、成功が決まる瞬間がない。
        このため、この失敗だけは時間で終える。動いていない時間と、利用上限の解除を待つ時間は数えない。
        pyfltr: allow-comment(判断の理由)
        """
        streak = self.state.failure_streaks.get(STOPS)
        if streak is None:
            return
        seen = self._orchestrator_seen
        info = seen[1] if seen is not None and seen[0] == self.state.orchestrator else None
        if self._without_turn() or info is None or info.quota is not None:
            if now - float(streak.get("last", streak["since"])) >= SAVE_INTERVAL_SECONDS:
                streak["last"] = now
                self._save()
        elif info.status in ("running", "completed", None) and not alive(STOPS, streak, now):
            self._failure_ended(STOPS)

    def _outage_continues(self, now: float, error: OSError) -> None:
        """状態を読み書きできない間は、読み直すたびに失敗の記録も失うため、プロセスの中だけで数える。
        pyfltr: allow-comment(判断の理由)
        """
        if self._outage is None:
            self._outage = {"since": now, "proposal": self._outage_proposal()}
        outage = self._outage
        if "uwi" in outage or now - outage["since"] < FAILURE_NOTICE_SECONDS:
            return
        title = outage.setdefault("title", KINDS[STATE].title(int((now - outage["since"]) // 60)))
        context = outage.setdefault("context", {"kind": STATE, "cause": redact_secrets(f"{type(error).__name__}: {error}")})
        try:
            outage["uwi"] = self.ops.open_failure(outage["proposal"], title, context=context)
        except (Exception, SystemExit) as unsaved:  # noqa: BLE001
            print(
                f"WARNING process-loop: 失敗のUWIを保存できない。次の点検で再試行する: {redact_secrets(str(unsaved))}",
                flush=True,
            )

    def _outage_proposal(self) -> str:
        return f"{self.state.supervisor_id}/failure-state-{self.state.outages}"

    def _close_outage(self, proposal: str, uwi: str | None) -> None:
        self.state.recovered_failures[proposal] = uwi
        self.state.outages += 1

    def _outage_ended(self) -> None:
        if self._outage is None:
            return
        if "title" in self._outage:
            self._close_outage(self._outage["proposal"], self._outage.get("uwi"))
        # 状態を書かずに終わった点検は、書けるようになった証拠にならない。 pyfltr: allow-comment(判断の理由)
        self._save()
        self._outage = None

    def _close_recovered_failure(self, proposal: str) -> None:
        try:
            self.ops.close_failure(proposal, self.state.recovered_failures[proposal])
        except (Exception, SystemExit) as error:  # noqa: BLE001
            print(
                f"WARNING process-loop: 復旧した操作のUWIを終了できない。次の点検で再試行する: {redact_secrets(str(error))}",
                flush=True,
            )
            return
        del self.state.recovered_failures[proposal]
        self._save()

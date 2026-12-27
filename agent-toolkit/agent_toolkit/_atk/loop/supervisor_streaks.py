from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import (
    FAILURE_NOTICE_SECONDS,
    FAILURE_PAUSE_SECONDS,
    FAILURE_WINDOW_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
    FailureDisplay,
    FailureStreak,
    Operations,
    State,
)
from agent_toolkit._common.diagnostic_redaction import redact_secrets

AGENTS_HINT = "状態ディレクトリのagents-runner/runner.logとsteward.logで、担当のプロセスが始まらない理由を確かめる"

FAILURE_STALE_SECONDS = FAILURE_NOTICE_SECONDS + LAUNCH_TIMEOUT_SECONDS
LAUNCH_FAILURE_STALE_SECONDS = FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS
STOPS_FAILURE_STALE_SECONDS = 2 * (FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS)
SAVE_INTERVAL_SECONDS = 60
_TOLD_TO_THE_ORCHESTRATOR = "audit_query"


def alive(streak: FailureStreak, now: float) -> bool:
    last = streak.get("last", streak.get("since"))
    limit = streak.get("stale_after", FAILURE_STALE_SECONDS)
    return isinstance(last, (int, float)) and isinstance(limit, (int, float)) and now - float(last) <= float(limit)


class Outage(TypedDict):
    since: float
    proposal: str
    asked: bool
    uwi: NotRequired[str]


class FailureStreaks:
    ops: Operations
    state: State
    _outage: Outage | None = None

    if TYPE_CHECKING:

        def _save(self) -> None: ...
        def _without_turn(self) -> bool: ...

    def _failure_continues(
        self,
        now: float,
        key: str,
        label: str,
        reason: str,
        detail: str = "",
        *,
        show_reason: bool = True,
        notify_user: bool = True,
        hint: str = AGENTS_HINT,
        stale_after: float = FAILURE_STALE_SECONDS,
        auth: Mapping[str, Any] | None = None,
    ) -> None:
        reason, detail = redact_secrets(reason), redact_secrets(detail)
        streaks = self.state.failure_streaks
        streak: FailureStreak | None = streaks.get(key)
        shown: FailureDisplay = {"stale_after": stale_after, "label": label, "show_reason": show_reason, "hint": hint}
        if auth is not None:
            shown["auth"] = dict(auth)
        # 理由が変わっても成功した証拠にはならないため、数え続ける。 pyfltr: allow-comment(判断の理由)
        if streak is None or not alive(streak, now):
            if streak is not None:
                self._failure_ended(key)
            streak = streaks[key] = {"reason": reason, "since": now, "notified": False, "last": now, **shown}
            self._save()
        else:
            changed = any(streak.get(name) != value for name, value in shown.items())
            if changed or now - float(streak.get("last", streak["since"])) >= SAVE_INTERVAL_SECONDS:
                streak.update(last=now, reason=reason, **shown)
                self._save()
        since = float(streak["since"])
        if streak.get("notified") or now - since < FAILURE_NOTICE_SECONDS:
            return
        # 新しい操作の失敗が、届かない伝言のまま残らないよう、オーケストレーターに任せる操作だけを名指しする。
        # pyfltr: allow-comment(判断の理由)
        asks_user = "proposal" in streak or self._without_turn() or key != _TOLD_TO_THE_ORCHESTRATOR
        notify = notify_user and not any(
            other.get("notified") and alive(other, now) and ("proposal" in other or not asks_user)
            for name, other in streaks.items()
            if name != key
        )
        if not notify and streak.get("logged"):
            return
        minutes = int((now - since) // 60)
        if not streak.get("logged"):
            streak["logged"] = True
            print(
                "ERROR process-loop: "
                f"{label}が{clock(since)}から{minutes}分失敗し続けている。{hint}。"
                f"最後の失敗: {reason}" + (f": {detail}" if detail else ""),
                flush=True,
            )
        if notify:
            if key == "launch" and not streak.get("distribution_checked"):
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
            title = f"process-loopの{label}が{minutes}分失敗し続けている" + (f"（{reason}）" if show_reason else "")
            ident = f"failure-{key}-{int(since * 1000)}"
            if asks_user:
                if "proposal" not in streak:
                    streak.update(proposal=f"{self.state.supervisor_id}/{ident}", title=title)
                    self._save()
                context = {"auth": streak.get("auth"), "update": streak.get("update")}
                try:
                    streak["uwi"] = self.ops.open_failure(str(streak["proposal"]), str(streak["title"]), context=context)
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        f"WARNING process-loop: 失敗のUWIを保存できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
            else:
                self.state.pending.append({"id": ident, "note": f"{title}。{hint}。現在も続いていれば対処する。"})
            streak["notified"] = True
        self._save()

    def _failure_ended(self, key: str) -> str | None:
        streak = self.state.failure_streaks.pop(key, None)
        if streak is None:
            return None
        if "proposal" in streak:
            self.state.recovered_failures[streak["proposal"]] = streak.get("uwi")
        self._save()
        return streak.get("proposal")

    def _reconcile_failure_questions(self, now: float) -> None:
        for key, streak in list(self.state.failure_streaks.items()):
            if "proposal" not in streak:
                continue
            if key in {"launch", "stops"} and self._without_turn():
                # 解除を待って起動を試さない時間は、失敗が止んだ時間に含めない。 pyfltr: allow-comment(判断の理由)
                if now - float(streak.get("last", streak["since"])) >= SAVE_INTERVAL_SECONDS:
                    streak["last"] = now
                    self._save()
            elif not alive(streak, now):
                self._failure_ended(key)
        for proposal in list(self.state.recovered_failures):
            self._close_recovered_failure(proposal)

    def _outage_continues(self, now: float, error: OSError) -> None:
        """状態を読み書きできない間は、読み直すたびに失敗の記録も失うため、プロセスの中だけで数える。
        pyfltr: allow-comment(判断の理由)
        """
        if self._outage is None:
            proposal = f"{self.state.supervisor_id}/failure-state-{int(now * 1000)}"
            self._outage = {"since": now, "proposal": proposal, "asked": False}
        outage = self._outage
        if "uwi" in outage or now - outage["since"] < FAILURE_NOTICE_SECONDS:
            return
        minutes = int((now - outage["since"]) // 60)
        title = f"process-loopの状態の読み書きが{minutes}分失敗し続けている（{type(error).__name__}）"
        outage["asked"] = True
        try:
            outage["uwi"] = self.ops.open_failure(outage["proposal"], title)
        except (Exception, SystemExit) as unsaved:  # noqa: BLE001
            print(
                f"WARNING process-loop: 失敗のUWIを保存できない。次の点検で再試行する: {redact_secrets(str(unsaved))}",
                flush=True,
            )

    def _outage_ended(self) -> None:
        if self._outage is None:
            return
        if self._outage["asked"]:
            self.state.recovered_failures[self._outage["proposal"]] = self._outage.get("uwi")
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

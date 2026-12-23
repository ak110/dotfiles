"""同じ失敗が続く場合は伝言で対処を促し、担当の不在時だけUWIを起こす。  pyfltr: allow-comment

別の操作が同じ障害で止まっても、最初の失敗が続く間はjournalにだけ記録する。
失敗の記録が途絶えたときも、最後の時刻から操作ごとの期限が過ぎればUWIを閉じる。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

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
"""失敗が続いた時に確認手順の既定。journalと伝言に出す。  pyfltr: allow-comment"""

# 止んだとみなすまでの時間は、操作ごとの失敗の記録の間隔の最長から導き、ここに集める。  # pyfltr: allow-comment
FAILURE_STALE_SECONDS = FAILURE_NOTICE_SECONDS + LAUNCH_TIMEOUT_SECONDS
"""既定（送信と監査役の照会）。失敗は点検ごとに記録されるため、通知の上限と起動の待ちの和にする。  pyfltr: allow-comment"""
LAUNCH_FAILURE_STALE_SECONDS = FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS
"""起動の失敗の間隔は最長で休止の長さになる。余裕を停止の窓で取る。  pyfltr: allow-comment"""
STOPS_FAILURE_STALE_SECONDS = 2 * (FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS)
"""止まり続ける失敗は停止の上限に届いた時だけ記録され、間隔が最長で休止と窓の和になるため2倍にする。  pyfltr: allow-comment"""
SAVE_INTERVAL_SECONDS = 60
"""同じ失敗が続く間に最後の失敗の時刻を保存する間隔。止んだとみなす時間より十分短くする。  pyfltr: allow-comment"""


def alive(streak: FailureStreak, now: float) -> bool:
    """失敗の記録が今も続いている失敗を表すか。最後の失敗（旧版の記録は最初の失敗）の時刻で判定する。  pyfltr: allow-comment"""
    last = streak.get("last", streak.get("since"))
    limit = streak.get("stale_after", FAILURE_STALE_SECONDS)
    return isinstance(last, (int, float)) and isinstance(limit, (int, float)) and now - float(last) <= float(limit)


class FailureStreaks:
    """`Supervisor`が継承する。  pyfltr: allow-comment"""

    ops: Operations
    state: State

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
        """`key`の操作が`reason`で失敗した。同じ理由の失敗が上限の時間続いたら1回だけ通知する。  pyfltr: allow-comment

        `reason`は同じ失敗が続くかの照合に使う。内部の識別子なら`show_reason`を偽にし、伝言とUWIの題名に出さない。
        `hint`は確認手順で、journalと伝言に出す。
        `stale_after`は失敗の呼び出しの間隔の上限で、これを過ぎた記録は止んだとみなす（`alive`）。
        `reason`と`detail`は例外文や子の出力を含みうるため、状態・journal・UWIの題名へ渡す前に秘匿値を伏せる。
        """
        reason, detail = redact_secrets(reason), redact_secrets(detail)
        streaks = self.state.failure_streaks
        streak: FailureStreak | None = streaks.get(key)
        shown: FailureDisplay = {"stale_after": stale_after, "label": label, "show_reason": show_reason, "hint": hint}
        if auth is not None:
            shown["auth"] = dict(auth)
        if streak is None or streak.get("reason") != reason or not alive(streak, now):
            if streak is not None:
                self._failure_ended(key)
            streak = streaks[key] = {"reason": reason, "since": now, "notified": False, "last": now, **shown}
            self._save()
        else:
            # 表示の項目が変わった時と、最後の失敗の時刻が保存の間隔だけ進んだときだけ保存する。  # pyfltr: allow-comment
            changed = any(streak.get(name) != value for name, value in shown.items())
            if changed or now - float(streak.get("last", streak["since"])) >= SAVE_INTERVAL_SECONDS:
                streak.update(last=now, **shown)
                self._save()
        since = float(streak["since"])
        if streak.get("notified") or now - since < FAILURE_NOTICE_SECONDS:
            return
        notify = notify_user and not any(
            other.get("notified") and alive(other, now) for name, other in streaks.items() if name != key
        )
        if not notify and streak.get("logged"):
            return
        minutes = int((now - since) // 60)
        if not streak.get("logged"):
            streak["logged"] = True
            print(
                "ERROR process-loop: "
                f"{label}が{clock(since)}から{minutes}分、同じ理由（{reason}）で失敗し続けている。{hint}。"
                f"最後の失敗: {detail or reason}",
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
            if "proposal" in streak or self._without_turn() or key in {"launch", "launch_query", "stops"}:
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

    def _failure_ended(self, key: str) -> None:
        streak = self.state.failure_streaks.pop(key, None)
        if streak is None:
            return
        if "proposal" in streak:
            self.state.recovered_failures[streak["proposal"]] = streak.get("uwi")
        self._save()

    def _reconcile_failure_questions(self, now: float) -> None:
        for key, streak in list(self.state.failure_streaks.items()):
            if "proposal" in streak and not alive(streak, now):
                self._failure_ended(key)
        for proposal, name in list(self.state.recovered_failures.items()):
            try:
                self.ops.close_failure(proposal, name)
            except (Exception, SystemExit) as error:  # noqa: BLE001
                print(
                    "WARNING process-loop: "
                    f"復旧した操作のUWIを終了できない。次の点検で再試行する: {redact_secrets(str(error))}",
                    flush=True,
                )
                continue
            del self.state.recovered_failures[proposal]
            self._save()

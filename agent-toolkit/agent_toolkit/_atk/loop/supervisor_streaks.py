"""スーパーバイザーの外部操作が同じ理由で失敗し続けたときに、ユーザーへ1回通知する。  pyfltr: allow-comment

監査役の起動照会とオーケストレーターへの送信は、失敗しても数えずに次の点検で試し直す。
管理サービスの受付が終了済みのプロセスを指したまま残るなど、試し直しでは解けない失敗が続いても誰も気付かないため、
同じ理由の失敗が`FAILURE_NOTICE_SECONDS`続いたら、journalに書き`ops.notify`で通知する。
失敗が止まった後に再び続けば、もう一度通知する。
管理サービスの停止のように1つの原因で複数の操作が失敗するため、通知済みの失敗が続く間は他の操作の失敗をjournalにだけ書き、
通知済みの失敗が止んでも続いていれば通知する。
成功の呼び出しが来ないまま失敗も止んだ記録（送る伝言がない間の送信など）は`alive`が偽になり、
抑止にもprocess-loop画面にも使わず、次の失敗から数え直す。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import (
    FAILURE_NOTICE_SECONDS,
    FAILURE_PAUSE_SECONDS,
    FAILURE_WINDOW_SECONDS,
    LAUNCH_TIMEOUT_SECONDS,
    Operations,
    State,
)

AGENTS_HINT = "atk agents listで管理サービス（agents_server）が応答するかを確かめる"
"""失敗が続いた時にユーザーが打てる手の既定。journalとprocess-loop画面に出す。  pyfltr: allow-comment"""

# 止んだとみなすまでの時間は、操作ごとの失敗の記録の間隔の最長から導き、ここに集める。  # pyfltr: allow-comment
FAILURE_STALE_SECONDS = FAILURE_NOTICE_SECONDS + LAUNCH_TIMEOUT_SECONDS
"""既定（送信と監査役の照会）。失敗は点検ごとに記録されるため、通知の上限と起動の待ちの和にする。  pyfltr: allow-comment"""
LAUNCH_FAILURE_STALE_SECONDS = FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS
"""起動の失敗の間隔は最長で休止の長さになる。余裕を停止の窓で取る。  pyfltr: allow-comment"""
STOPS_FAILURE_STALE_SECONDS = 2 * (FAILURE_WINDOW_SECONDS + FAILURE_PAUSE_SECONDS)
"""止まり続ける失敗は停止の上限に届いた時だけ記録され、間隔が最長で休止と窓の和になるため2倍にする。  pyfltr: allow-comment"""
SAVE_INTERVAL_SECONDS = 60
"""同じ失敗が続く間に最後の失敗の時刻を保存する間隔。止んだとみなす時間より十分短くする。  pyfltr: allow-comment"""


def alive(streak: dict[str, Any], now: float) -> bool:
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
    ) -> None:
        """`key`の操作が`reason`で失敗した。同じ理由の失敗が上限の時間続いたら1回だけ通知する。  pyfltr: allow-comment

        `reason`は同じ失敗が続くかの照合に使う。内部の識別子なら`show_reason`を偽にし、通知の題名とprocess-loop画面に出さない。
        `hint`はユーザーが打てる手で、journalと画面に出す。
        `stale_after`は失敗の呼び出しの間隔の上限で、これを過ぎた記録は止んだとみなす（`alive`）。
        """
        streaks = self.state.failure_streaks
        streak = streaks.get(key)
        shown = {"stale_after": stale_after, "label": label, "show_reason": show_reason, "hint": hint}
        if streak is None or streak.get("reason") != reason or not alive(streak, now):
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
                f"{label}が{clock(since)}から{minutes}分、同じ理由（{reason}）で失敗し続けている。{hint}。"
                f"最後の失敗: {detail or reason}",
                flush=True,
            )
        if notify:
            streak["notified"] = True
        self._save()
        if notify:
            self.ops.notify(f"process-loopの{label}が{minutes}分失敗し続けている" + (f"（{reason}）" if show_reason else ""))

    def _failure_ended(self, key: str) -> None:
        if self.state.failure_streaks.pop(key, None) is not None:
            self._save()

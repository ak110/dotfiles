"""スーパーバイザーの外部操作が同じ理由で失敗し続けた時に、ユーザーへ1回通知する。  pyfltr: allow-comment

監査役の起動照会とオーケストレーターへの送信は、失敗しても数えずに次の点検で試し直す。
管理サービスの受付が終了済みのプロセスを指したまま残るなど、試し直しでは解けない失敗が続いても誰も気付かないため、
同じ理由の失敗が`FAILURE_NOTICE_SECONDS`続いたら、journalに書き`ops.notify`で通知する。
失敗が止まった後に再び続けば、もう一度通知する。
管理サービスの停止のように1つの原因で複数の操作が失敗するため、通知済みの失敗が続く間は他の操作の失敗をjournalにだけ書き、
通知済みの失敗が止んでも続いていれば通知する。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_NOTICE_SECONDS, Operations, State

AGENTS_HINT = "atk agents listで管理サービス（agents_server）が応答するかを確かめる"
"""失敗が続いた時にユーザーが打てる手の既定。journalとprocess-loop画面に出す。  pyfltr: allow-comment"""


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
        shown: str | None = None,
        hint: str = AGENTS_HINT,
    ) -> None:
        """`key`の操作が`reason`で失敗した。同じ理由の失敗が上限の時間続いたら1回だけ通知する。  pyfltr: allow-comment

        `reason`は同じ失敗が続くかの照合に使い、通知の題名とprocess-loop画面には`shown`（省略時は`reason`。空なら理由を出さない）と
        打てる手`hint`を出す。
        """
        streaks = self.state.failure_streaks
        streak = streaks.get(key)
        shown = reason if shown is None else shown
        if streak is None or streak.get("reason") != reason:
            streaks[key] = {"reason": reason, "since": now, "notified": False, "label": label, "shown": shown, "hint": hint}
            self._save()
            return
        since = float(streak.get("since") or now)
        if streak.get("notified") or now - since < FAILURE_NOTICE_SECONDS:
            return
        noticed = any(other.get("notified") for name, other in streaks.items() if name != key)
        if noticed and streak.get("logged"):
            return
        minutes = int((now - since) // 60)
        streak.update(label=label, shown=shown, hint=hint)
        if not streak.get("logged"):
            streak["logged"] = True
            print(
                f"{label}が{clock(since)}から{minutes}分、同じ理由（{reason}）で失敗し続けている。{hint}。"
                f"最後の失敗: {detail or reason}",
                flush=True,
            )
        if not noticed:
            streak["notified"] = True
        self._save()
        if not noticed:
            self.ops.notify(f"process-loopの{label}が{minutes}分失敗し続けている" + (f"（{shown}）" if shown else ""))

    def _failure_ended(self, key: str) -> None:
        if self.state.failure_streaks.pop(key, None) is not None:
            self._save()

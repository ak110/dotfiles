"""スーパーバイザーの外部操作が同じ理由で失敗し続けた時に、ユーザーへ1回通知する。  pyfltr: allow-comment

監査役の起動照会とオーケストレーターへの送信は、失敗しても数えずに次の点検で試し直す。
管理サービスの受付が終了済みのプロセスを指したまま残るなど、試し直しでは解けない失敗が続いても誰も気付かないため、
同じ理由の失敗が`FAILURE_NOTICE_SECONDS`続いたら、journalに書き`ops.notify`で通知する。
失敗が止まった後に再び続けば、もう一度通知する。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agent_toolkit._atk.loop.supervisor_lines import clock
from agent_toolkit._atk.loop.supervisor_records import FAILURE_NOTICE_SECONDS, Operations, State


class FailureStreaks:
    """`Supervisor`が継承する。  pyfltr: allow-comment"""

    ops: Operations
    state: State

    if TYPE_CHECKING:

        def _save(self) -> None: ...

    def _failure_continues(self, now: float, key: str, label: str, reason: str, detail: str = "") -> None:
        """`key`の操作が`reason`で失敗した。同じ理由の失敗が上限の時間続いたら1回だけ通知する。  pyfltr: allow-comment"""
        streaks = self.state.failure_streaks
        streak = streaks.get(key)
        if streak is None or streak.get("reason") != reason:
            streaks[key] = {"reason": reason, "since": now, "notified": False}
            self._save()
            return
        since = float(streak.get("since") or now)
        if streak.get("notified") or now - since < FAILURE_NOTICE_SECONDS:
            return
        streak["notified"] = True
        self._save()
        minutes = int((now - since) // 60)
        print(
            f"{label}が{clock(since)}から{minutes}分、同じ理由（{reason}）で失敗し続けている。"
            f"管理サービス（agents_server）が応答するかをatk agents listで確かめる。最後の失敗: {detail or reason}",
            flush=True,
        )
        self.ops.notify(f"process-loopの{label}が{minutes}分失敗し続けている（{reason}）")

    def _failure_ended(self, key: str) -> None:
        if self.state.failure_streaks.pop(key, None) is not None:
            self._save()

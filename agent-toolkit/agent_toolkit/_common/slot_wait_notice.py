"""共有の実行枠を待ち始めたことの通知を、枠に参加する入口でそろえる。  pyfltr: allow-comment

出力がないまま待つと、呼出元は待機と停止を区別できない。
入口ごとに文面を書くと、入口を作り直したときに通知が抜けるため、文面と項目をここに集める。
"""

from __future__ import annotations

import collections.abc
import sys

from pyfltr.command import execution_slot


def notifier(subject: str, action: str, note: str = "") -> collections.abc.Callable[[execution_slot.SlotOwner | None], None]:
    """`execution_slot.hold`の`on_wait`へ渡す、待機の開始を標準エラーへ1回出力する関数を返す。  pyfltr: allow-comment

    `subject`は出力の先頭に置く入口の名前、`action`は解放の後に行う処理、`note`は続けて添える補足である。
    示す保持者の情報はpyfltrの`execution-slot`の警告とそろえる。
    """

    def notify(owner: execution_slot.SlotOwner | None) -> None:
        if owner is None:
            holder = "保持者の記録を読めない"
        else:
            holder = f"label={owner.label}、pid={owner.pid}、cwd={owner.cwd}、acquired_at={owner.acquired_at}"
        print(
            f"{subject}: 同じOSアカウントで別の検証が実行枠を保持しているため（{holder}）、"
            f"その解放を待ってから{action}。{note}",
            file=sys.stderr,
            flush=True,
        )

    return notify

"""入口ごとに文面を書くと、入口を作り直したときに通知が抜けるため、文面と項目をここに集める。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections.abc
import sys

from pyfltr.command import execution_slot


def notifier(subject: str, action: str, note: str = "") -> collections.abc.Callable[[execution_slot.SlotOwner | None], None]:
    """示す保持者の情報はpyfltrの`execution-slot`の警告とそろえる。 pyfltr: allow-comment(連動先)"""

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

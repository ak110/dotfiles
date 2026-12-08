"""スーパーバイザーの常駐ループが、WIの所有の照合を定期的に行う。  pyfltr: allow-comment

オーケストレーターのatkの操作はスーパーバイザーの会話IDで動く（`orchestrator_identity.py`）。
所有の照合（`lease.reconcile`）は`atk wi list`・`atk status`・agents_serverの照会でも実行するが、
照会する主体が居ない時間にも、所有者が終わった項目をinboxへ戻すため、スーパーバイザーが定期的に行う。
照会者はスーパーバイザーの会話ID（`supervisor_id`）とし、旧版の`lease`をスーパーバイザーの会話IDで持つ項目を
期限の無い`owner`へ移す。
"""

from __future__ import annotations

import dataclasses
import datetime
import pathlib

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import private_notes as _private_notes

INTERVAL_SECONDS = 900.0
"""照合の間隔。  pyfltr: allow-comment"""


def reconcile(supervisor_id: str, now: datetime.datetime, notes: pathlib.Path | None = None) -> lease.Result | None:
    """スーパーバイザーの会話IDを照会者として照合し、結果を返す。

    private-notesが無いか照合できなければ`None`を返す。  pyfltr: allow-comment
    """
    location = _private_notes.default_private_notes() if notes is None else notes
    if not (location / ".git").exists():
        return None
    # 状態ファイルの書き込み前や交代の途中でも、照会者自身をスーパーバイザーとして判定する。  pyfltr: allow-comment
    base = lease.observer({children.SESSION_ENV: supervisor_id})
    observer = dataclasses.replace(base, supervisor=lambda: (supervisor_id, True))
    return lease.reconcile(location, now=now, observer=observer)

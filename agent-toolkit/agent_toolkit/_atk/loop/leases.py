"""スーパーバイザーの会話IDで着手したWIのリースを、スーパーバイザーが動いている間だけ延長する。  pyfltr: allow-comment

オーケストレーターのatkの操作はスーパーバイザーの会話IDで動く（`orchestrator_identity.py`）ので、
リースの会話はスーパーバイザーの会話ID（`supervisor_id`）になる。
リースは照会した会話自身の`atk wi list`が延長するが、スーパーバイザーの会話IDで照会する主体はスーパーバイザーのほかに無い。
そこでスーパーバイザーの常駐ループが、`atk wi list`と同じ点検（`lease.reconcile`）を、
スーパーバイザーの会話IDを照会者として定期的に行う。
スーパーバイザーが止まれば延長されず、最後の延長から`lease.TTL`で期限に達し、その後の点検でinboxへ戻る。
"""

from __future__ import annotations

import datetime
import pathlib

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import private_notes as _private_notes

INTERVAL_SECONDS = 900.0
"""点検の間隔。延長は前回から`lease.RENEW_AFTER`（1時間）を過ぎた時だけ行うので、期限（6時間）より十分短くする。

pyfltr: allow-comment
"""


def renew(supervisor_id: str, now: datetime.datetime, notes: pathlib.Path | None = None) -> lease.Result | None:
    """スーパーバイザーの会話IDを照会者として点検し、結果を返す。

    private-notesが無いか点検できなければ`None`を返す。  pyfltr: allow-comment
    """
    location = _private_notes.default_private_notes() if notes is None else notes
    if not (location / ".git").exists():
        return None
    observer = lease.observer({children.SESSION_ENV: supervisor_id})
    return lease.reconcile(location, now=now, observer=observer)

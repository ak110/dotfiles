"""マージキューから戻ったブランチは、中身と経緯を知る場所が直す。
戻す操作と着手し直す操作の間に、ほかの場所が同じWIへ着手するのを防ぐ。
渡した場所の常駐が止まっていれば誰も直さないため、期限を付ける。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping

from agent_toolkit._atk import place
from agent_toolkit._atk.wi.constants import WI_REWORK_KEY
from agent_toolkit._common import display_time

LIMIT = datetime.timedelta(hours=1)
"""戻したブランチは`high`で、`high`の担当は1時間以内に動き始める決まりに合わせる。 pyfltr: allow-comment(判断の理由)"""


def handed_off() -> dict[str, str]:
    here = place.current()
    fields = {"host": here.host, "user": here.user, "system": here.system}
    return {key: value for key, value in fields.items() if value}


def returned(data: Mapping[str, object], now: datetime.datetime) -> dict[str, object]:
    saved = data.get(WI_REWORK_KEY)
    if not isinstance(saved, dict):
        return dict(data)
    until = (now + LIMIT).astimezone().isoformat(timespec="seconds")
    return {**data, WI_REWORK_KEY: {**saved, "until": until}}


def kept_for_another_place(data: Mapping[str, object], now: datetime.datetime) -> bool:
    saved = data.get(WI_REWORK_KEY)
    if not isinstance(saved, dict) or not isinstance(host := saved.get("host"), str):
        return False
    until = display_time.parse_aware(saved.get("until"))
    user, system = (value if isinstance(value := saved.get(key), str) else None for key in ("user", "system"))
    return until is not None and now < until and not place.Place(host, user, system).same(place.current())

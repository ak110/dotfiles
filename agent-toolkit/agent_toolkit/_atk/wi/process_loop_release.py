"""process-loopのスーパーバイザーがオーケストレーターを起こすリリースの便の締切の算出。  pyfltr: allow-comment

便は壁時計の定時に置き、締切までに統合した変更だけを載せる。
"""

from __future__ import annotations

import time

RELEASE_SLOT_HOURS = (8, 12, 17)
"""リリースの便（ローカル時刻の時）。深夜の便は置かない。  pyfltr: allow-comment"""
RELEASE_CUTOFF_SECONDS = 3600
"""便の締切は便の1時間前とする。締切までにCIが成功した候補だけを載せ、便の時刻までにmasterへ届ける。  pyfltr: allow-comment"""


def release_cutoff(now: float) -> tuple[float, float]:
    """直近に締切を迎えた便の（締切、便の時刻）を返す。  pyfltr: allow-comment"""
    day = time.localtime(now)
    candidates = (
        time.mktime((day.tm_year, day.tm_mon, day.tm_mday - offset, hour, 0, 0, 0, 0, -1))
        for offset in (0, 1)
        for hour in RELEASE_SLOT_HOURS
    )
    slot = max(slot for slot in candidates if slot - RELEASE_CUTOFF_SECONDS <= now)
    return slot - RELEASE_CUTOFF_SECONDS, slot

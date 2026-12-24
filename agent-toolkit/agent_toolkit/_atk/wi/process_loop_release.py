from __future__ import annotations

import time

RELEASE_SLOT_HOURS = (3, 8, 12, 17, 22)
RELEASE_CUTOFF_SECONDS = 3600


def release_cutoff(now: float) -> tuple[float, float]:
    day = time.localtime(now)
    candidates = (
        time.mktime((day.tm_year, day.tm_mon, day.tm_mday - offset, hour, 0, 0, 0, 0, -1))
        for offset in (0, 1)
        for hour in RELEASE_SLOT_HOURS
    )
    slot = max(slot for slot in candidates if slot - RELEASE_CUTOFF_SECONDS <= now)
    return slot - RELEASE_CUTOFF_SECONDS, slot

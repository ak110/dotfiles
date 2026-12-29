from __future__ import annotations

import os
import re

LANE_ID = re.compile(r"(?:improvement-)?lane-(?:[0-9]{2}|[0-9]{8}-[0-9]{6}-[0-9]{3})\Z")


def host_lane_cap(cpu_count: int | None = None) -> int:
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return max(4, cpus // 2)


def lane_bound(count: int, *, cpu_count: int | None = None) -> int:
    return min((count + 9) // 10, host_lane_cap(cpu_count))

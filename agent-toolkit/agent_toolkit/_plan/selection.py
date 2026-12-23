"""レーンの割当識別子の形と、割り当てるWIの件数から決めるレーン数の上限。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import re

# 割当の識別子。初回は表示番号と同じ`lane-NN`、回収後の番号を使う新設の割当は先頭WIのIDから作る。  # pyfltr: allow-comment
LANE_ID = re.compile(r"lane-(?:[0-9]{2}|[0-9]{8}-[0-9]{6}-[0-9]{3})\Z")


def host_lane_cap(cpu_count: int | None = None) -> int:
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return max(4, cpus // 2)


def lane_bound(count: int, *, cpu_count: int | None = None) -> int:
    return min((count + 9) // 10, host_lane_cap(cpu_count))

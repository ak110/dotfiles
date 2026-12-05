"""巡回の起動コマンドが届けるリリースの便と緊急便の判定。  pyfltr: allow-comment

便は壁時計の定時に置き、締切までに統合した変更だけを載せる。
緊急便は優先区分urgentのWIが既定ブランチへ未反映の間、一定の間隔で届け直す。
"""

from __future__ import annotations

import hashlib
import time

from agent_toolkit._common import display_time

RELEASE_SLOT_HOURS = (8, 12, 17)
"""リリースの便（ローカル時刻の時）。深夜の便は置かない。  pyfltr: allow-comment"""
RELEASE_CUTOFF_SECONDS = 3600
"""便の締切は便の1時間前とする。締切までにCIが成功した候補だけを載せ、便の時刻までにmasterへ届ける。  pyfltr: allow-comment"""
URGENT_RELEASE_RETRY_SECONDS = 1800
"""緊急便の項目を届け直す間隔。修正のCIが未完了で見送った緊急便を、CIの完了後に判定し直す。  pyfltr: allow-comment"""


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


def release_notices(
    now: float, target: str, unreleased_at: float, urgent_wis: tuple[str, ...], oldest: str
) -> list[tuple[str, str, str]]:
    """未リリースの変更に届ける（識別子、本文、公開の種類）を返す。`oldest`は最古の未反映commit。  pyfltr: allow-comment"""
    notices = []
    if urgent := "、".join(urgent_wis):
        retry = max(0, int((now - unreleased_at) // URGENT_RELEASE_RETRY_SECONDS))
        notices.append(
            (
                f"release:{target}:urgent:{hashlib.sha256(urgent.encode()).hexdigest()[:16]}:{retry}",
                f"緊急便（{target}）: 優先区分urgentのWI {urgent} が既定ブランチへ未反映。{oldest}"
                "便を待たず、対象のプロジェクトのリリース手順で、このWIの修正を含む候補から緊急便を判定する（公開担当へ渡す）。"
                "修正のCIが未完了で見送った時も、未反映の間は30分ごとに届け直す。進行中の緊急便があれば重ねない",
                "urgent_release",
            )
        )
    cutoff, slot = release_cutoff(now)
    if unreleased_at <= cutoff:
        notices.append(
            (
                f"release:{target}:{time.strftime('%Y%m%d-%H', time.localtime(slot))}",
                f"リリースの便（{target}）: {display_time.format_display_time(slot)}の便、締切"
                f"{display_time.format_display_time(cutoff)}。{oldest}"
                "締切までにCIが成功した最新の候補で、対象のプロジェクトのリリース手順を進める（公開担当へ渡す）",
                "release",
            )
        )
    return notices

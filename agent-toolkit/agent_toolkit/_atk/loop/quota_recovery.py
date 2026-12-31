"""手順書で毎回の照会を求めても、2026年12月24〜30日はキューの再判定の約半分以下でしか照会されず、
枠が戻っても、枠を理由に待たせた仕事が残った。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import json
import pathlib

from agent_toolkit._atk import launch_admission_port
from agent_toolkit._atk.loop import surplus
from agent_toolkit._common import claude_quota_guard, usage_observation
from agent_toolkit._common.atomic_file import atomic_write

_SEEN = pathlib.PurePath("commands", "usage-seen.json")
_BLOCKED = "claude:new-work-blocked"
_DROP_PERCENT = 3.0
_SHORT_LIMIT_PERCENT = 95.0
"""5時間枠は1日に何度も戻るため、尽きかけて仕事を待たせうる時だけ知らせる。 pyfltr: allow-comment(判断の理由)"""


def _used(window: usage_observation.DisplayWindow, now: float) -> float | None:
    if window["resets_at"] is not None and window["resets_at"] <= now:
        return 0.0
    return 100.0 if window["rejected"] else window["used_percent"]


def _read(path: pathlib.Path) -> dict[str, float]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return {key: value for key, value in found.items() if isinstance(value, int | float)} if isinstance(found, dict) else {}


def _new_work_blocked(now: float) -> bool | None:
    window, _ = claude_quota_guard.observed(now=now)
    if claude_quota_guard.stale(window, now=now):
        return None
    return launch_admission_port.admissions().claude_new_work_block() is not None


def observe(directory: pathlib.Path, now: float) -> list[str]:
    path = directory / _SEEN
    seen = _read(path)
    current = dict(seen)
    found = []
    claude_week_recovered = False
    for window in surplus.observed_windows(now, ())[0]:
        if (used := _used(window, now)) is None or window["engine"] not in surplus.NAMES:
            continue
        key = f"{window['engine']}:{window['account']}:{window['window_id']}"
        before, current[key] = seen.get(key), used
        weekly = surplus.is_weekly(window)
        if before is None or used >= before - _DROP_PERCENT or (not weekly and before < _SHORT_LIMIT_PERCENT):
            continue
        name = surplus.NAMES[window["engine"]]
        claude_week_recovered |= weekly and window["engine"] == "claude"
        found.append(f"{name}の{'週' if weekly else '5時間'}の枠 {window['window_id']}（使用率 {before:.0f}%→{used:.0f}%）")
    if (blocked := _new_work_blocked(now)) is not None:
        if seen.get(_BLOCKED) and not blocked and not claude_week_recovered:
            found.append("Claudeの週の枠（ペース保護などの停止が解け、新しい仕事を始められる）")
        current[_BLOCKED] = float(blocked)
    elif claude_week_recovered:
        current[_BLOCKED] = 0.0
    if current != seen:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(current, ensure_ascii=False) + "\n")
    return found

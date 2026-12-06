"""監督が統括を起こす契機のうち、急ぎのWIの新着を見つける。  pyfltr: allow-comment

選定の判断は統括が持ち、ここは着手前（inbox・processing）で`priority: urgent`のWIの名前を返すだけである。
監督は30秒ごとに呼ぶので、更新時刻が変わらないファイルは前回の判定を使い、本文の読み直しを省く。
"""

from __future__ import annotations

import pathlib

from agent_toolkit._atk.wi import priority as _priority
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_state_from_metadata, iter_entry_paths
from agent_toolkit._common.next_action import ActionableError


class UrgentScan:
    def __init__(self) -> None:
        self._cache: dict[pathlib.Path, tuple[int, bool]] = {}

    def __call__(self, private_notes: pathlib.Path) -> list[str]:
        found: list[str] = []
        cache: dict[pathlib.Path, tuple[int, bool]] = {}
        for path in iter_entry_paths(private_notes, on_error=lambda _error: None):
            try:
                mtime = path.stat().st_mtime_ns
                cached = self._cache.get(path)
                urgent = cached[1] if cached is not None and cached[0] == mtime else _is_urgent(path)
            except OSError, UnicodeDecodeError, ActionableError:
                continue
            cache[path] = (mtime, urgent)
            if urgent:
                found.append(path.name)
        self._cache = cache
        return found


def _is_urgent(path: pathlib.Path) -> bool:
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    metadata = parsed[0] if parsed is not None else {}
    return (
        _priority.priority_of(metadata) == _priority.URGENT
        and entry_state_from_metadata(path, metadata) in WI_PROCESSABLE_STATES
    )

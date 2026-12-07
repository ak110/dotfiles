"""スーパーバイザーがオーケストレーターを起こす契機のうち、急ぎのWIの新着を見つける。  pyfltr: allow-comment

選定の判断はオーケストレーターが持ち、ここは着手前（inbox・processing）で`priority: urgent`のWIの名前を返すだけである。
スーパーバイザーは30秒ごとに呼ぶので、更新時刻が変わらないファイルは前回の判定を使い、本文の読み直しを省く。
他のホストが送った急ぎを定期の仕事の期日（30分）より前に届けるため、`SYNC_INTERVAL_SECONDS`ごとに
受信だけの同期（`pull_remote`。旧形式の移行と送信を行わない）でremoteを取り込んでから走査する。
直近に他の同期があれば省き、同期できない回はローカルだけを読む。
"""

from __future__ import annotations

import pathlib
import subprocess
import time

import filelock

from agent_toolkit._atk.wi import priority as _priority
from agent_toolkit._atk.wi import sync as _sync
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_state_from_metadata, iter_entry_paths
from agent_toolkit._common.next_action import ActionableError

SYNC_INTERVAL_SECONDS = 300.0
_SYNC_LOCK_TIMEOUT_SECONDS = 5.0


class UrgentScan:
    def __init__(self, *, sync_remote: bool = False) -> None:
        self._cache: dict[pathlib.Path, tuple[int, bool]] = {}
        self._sync_remote = sync_remote
        self._synced_at: float | None = None

    def __call__(self, private_notes: pathlib.Path, *, now: float | None = None) -> list[str]:
        if self._sync_remote:
            self._refresh(private_notes, time.monotonic() if now is None else now)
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

    def _refresh(self, private_notes: pathlib.Path, now: float) -> None:
        if self._synced_at is not None and now - self._synced_at < SYNC_INTERVAL_SECONDS:
            return
        self._synced_at = now
        if not _sync.has_remote(private_notes):
            return
        try:
            with _sync.repo_lock(private_notes, timeout=_SYNC_LOCK_TIMEOUT_SECONDS):
                if not _sync.pulled_recently(private_notes):
                    _sync.pull_remote(private_notes)
        except (OSError, RuntimeError, subprocess.SubprocessError, filelock.Timeout, ActionableError) as error:
            print(f"急ぎのWIの取り込みでremoteと同期できない。ローカルだけを読む: {error}", flush=True)


def _is_urgent(path: pathlib.Path) -> bool:
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    metadata = parsed[0] if parsed is not None else {}
    return (
        _priority.priority_of(metadata) == _priority.URGENT
        and entry_state_from_metadata(path, metadata) in WI_PROCESSABLE_STATES
    )

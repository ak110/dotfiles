from __future__ import annotations

import dataclasses
import datetime
import itertools
import json
import math
import os
import pathlib
from collections.abc import Iterable, Iterator
from typing import Any

from agent_toolkit._common import display_time, host_homes, record_operations, record_rows, session_record_paths
from agent_toolkit._common.claude_usage_limit import RECHECK_SECONDS
from agent_toolkit._common.json_lines import split_lines

_TAIL_BYTES = 64 * 1024
type _Version = tuple[int, int, int, int, int]


@dataclasses.dataclass(frozen=True)
class UsageLimitState:
    resets_at: int | None
    limit_type: str | None = None

    def delay_seconds(self, now: float) -> float:
        return self.resets_at - now if self.resets_at is not None and self.resets_at > now else RECHECK_SECONDS

    def resets_at_iso(self) -> str | None:
        return datetime.datetime.fromtimestamp(self.resets_at).astimezone().isoformat() if self.resets_at is not None else None

    def describe(self) -> str:
        resets = display_time.format_display_time(self.resets_at, unknown="不明（一定間隔で確認する）")
        return f"Codexの利用上限（{self.limit_type or '不明'}）の解除待ち。解除予定: {resets}"


def thread_id_from_stream_lines(lines: Iterable[str]) -> str | None:
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str) and thread_id:
                return thread_id
    return None


def _records(path: pathlib.Path, *, events_only: bool = False) -> Iterator[dict[str, Any]]:
    with path.open("rb") as stream:
        yield from _decode_records(stream, events_only=events_only)


def _decode_records(lines: Iterable[bytes], *, events_only: bool) -> Iterator[dict[str, Any]]:
    for line in lines:
        if events_only and not record_rows.may_be_codex_event(line):
            continue
        if (record := record_rows.decode_row(line)) is not None:
            yield record


def used_percent(window: dict[str, Any]) -> float | None:
    used = window.get("used_percent", window.get("usedPercent"))
    if isinstance(used, bool) or not isinstance(used, int | float) or not math.isfinite(used):
        return None
    return float(used)


def from_rate_limits(rate_limits: Any) -> UsageLimitState:
    windows: list[tuple[float, str | None, int | None]] = []
    if isinstance(rate_limits, dict):
        for name in ("primary", "secondary"):
            window = rate_limits.get(name)
            if not isinstance(window, dict):
                continue
            used = used_percent(window)
            if used is None or used < 100:
                continue
            reset = window.get("resets_at", window.get("resetsAt"))
            reset = reset if isinstance(reset, int) and not isinstance(reset, bool) else None
            minutes = window.get("window_minutes", window.get("windowDurationMins"))
            limit_type = (
                {300: "five_hour", 10080: "seven_day"}.get(minutes)
                if isinstance(minutes, int) and not isinstance(minutes, bool)
                else None
            )
            windows.append((used, limit_type, reset))
    if not windows:
        return UsageLimitState(None)
    kinds = {window[1] for window in windows}
    limit_type = "seven_day" if "seven_day" in kinds else None if None in kinds else "five_hour"
    resets = [window[2] for window in windows]
    resets_at = max(value for value in resets if value is not None) if all(value is not None for value in resets) else None
    return UsageLimitState(resets_at, limit_type)


def from_rollout(path: pathlib.Path) -> UsageLimitState | None:
    try:
        return _read_rollout(path)
    except OSError:
        return None


def _read_rollout(path: pathlib.Path) -> UsageLimitState | None:
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            offset = max(0, before.st_size - _TAIL_BYTES)
            stream.seek(offset)
            tail = stream.read(_TAIL_BYTES)
        if len(tail) == before.st_size - offset and _version(before) == _version(path.stat()):
            if offset:
                _, _, tail = tail.partition(b"\n")
            known, latest = _limit_state(_decode_records(split_lines(tail), events_only=True), complete=offset == 0)
            if known:
                return latest
    except OSError:
        pass
    return _limit_state(_records(path, events_only=True), complete=True)[1]


def _version(stat: os.stat_result) -> _Version:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _limit_state(records: Iterable[dict[str, Any]], *, complete: bool) -> tuple[bool, UsageLimitState | None]:
    outcome_known = limits_known = complete
    latest: UsageLimitState | None = None
    rate_limits: Any = None
    for record in records:
        payload = record_rows.codex_event(record)
        if payload is None:
            continue
        kind = payload.get("type")
        if (count := record_operations.token_count(payload)) is not None:
            rate_limits = count.rate_limits
            limits_known = True
        elif kind == "task_started":
            latest = None
            outcome_known = True
        elif kind == "task_complete":
            error = payload.get("error")
            limited = isinstance(error, dict) and error.get("codex_error_info") == "usage_limit_exceeded"
            outcome_known = not limited or limits_known
            latest = from_rate_limits(rate_limits) if limited and limits_known else None
    return outcome_known, latest


def from_thread(
    thread_id: str | None, *, codex_home: pathlib.Path | None = None, written_since: float | None = None
) -> UsageLimitState | None:
    if not thread_id:
        return None
    sessions, archive = session_record_paths.codex_record_roots(host_homes.codex_home() if codex_home is None else codex_home)
    candidates = itertools.chain(
        (
            path
            for directory in session_record_paths.codex_thread_directories(sessions, thread_id) or ()
            for path in directory.glob("rollout-*.jsonl")
        ),
        archive.glob("rollout-*.jsonl"),
        sessions.glob("*/*/*/rollout-*.jsonl"),
    )
    found = next((path for path in candidates if path.name.endswith(f"-{thread_id}.jsonl")), None)
    # 更新時刻を1秒単位でしか残さないファイルシステム（ext3など）がある。 pyfltr: allow-comment(外部制約)
    if found is None or (written_since is not None and found.stat().st_mtime < math.floor(written_since)):
        return None
    return from_rollout(found)

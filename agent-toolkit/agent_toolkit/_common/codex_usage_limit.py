"""Codexの保存済みロールアウトから、利用上限による停止と解除予定を読む。"""

from __future__ import annotations

import dataclasses
import datetime
import io
import itertools
import json
import math
import os
import pathlib
import time
from collections.abc import Iterable, Iterator
from typing import Any

from agent_toolkit._common import display_time, host_homes, session_record_paths
from agent_toolkit._common.claude_usage_limit import RECHECK_SECONDS

_MTIME_SLACK_SECONDS = 60.0
"""起動時刻より前の更新時刻でも開いて判定する幅。

記録内の時刻と更新時刻のずれ（更新時刻の粒度、ネットワークファイルシステムの時計）を吸収する。
"""

_TAIL_BYTES = 64 * 1024
type _Version = tuple[int, int, int, int, int]


@dataclasses.dataclass(frozen=True)
class UsageLimitState:
    """新しいturnによって解除されていない上限失敗。"""

    resets_at: int | None
    limit_type: str | None = None

    def delay_seconds(self, now: float) -> float:
        return self.resets_at - now if self.resets_at is not None and self.resets_at > now else RECHECK_SECONDS

    def resets_at_iso(self) -> str | None:
        return datetime.datetime.fromtimestamp(self.resets_at, datetime.UTC).isoformat() if self.resets_at is not None else None

    def describe(self) -> str:
        """待機する利用枠と解除予定を説明する。"""
        resets = display_time.format_display_time(self.resets_at, unknown="不明（一定間隔で確認する）")
        return f"Codexの利用上限（{self.limit_type or '不明'}）の解除待ち。解除予定: {resets}"


def thread_id_from_stream_lines(lines: Iterable[str]) -> str | None:
    """`codex exec --json`のthread.startedからthread IDを得る。"""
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
    with path.open(encoding="utf-8", errors="replace") as stream:
        yield from _decode_records(stream, events_only=events_only)


def _decode_records(lines: Iterable[str], *, events_only: bool) -> Iterator[dict[str, Any]]:
    for line in lines:
        # 上限判定に限って不要な行を省き、Unicodeエスケープの可能性があればデコードする。  # pyfltr: allow-comment
        if events_only and "event_msg" not in line and "\\u" not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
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
    # 同時に枯渇した窓は、すべてが解除される時刻まで待つ。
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


class RolloutMonitor:
    def __init__(self) -> None:
        self._clear: tuple[pathlib.Path, _Version] | None = None

    def check(self, path: pathlib.Path) -> UsageLimitState | None:
        try:
            version = _version(path.stat())
            # pyfltr: allow-comment 秒単位の時刻の場合、直近に同じサイズで書き換えても時刻が一致し得る。
            fresh_coarse_stamp = any(ns % 1_000_000_000 == 0 and ns >= time.time_ns() - 2_000_000_000 for ns in version[-2:])
            if not fresh_coarse_stamp and self._clear == (path, version):
                return None
            self._clear = None
            result = _read_rollout(path)
            if result is None and not fresh_coarse_stamp and _version(path.stat()) == version:
                self._clear = (path, version)
            return result
        except OSError:
            self._clear = None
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
            with io.StringIO(tail.decode("utf-8", errors="replace"), newline=None) as lines:
                known, latest = _limit_state(_decode_records(lines, events_only=True), complete=offset == 0)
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
        payload = record.get("payload")
        if record.get("type") != "event_msg" or not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "token_count":
            rate_limits = payload.get("rate_limits")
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


def from_thread(thread_id: str | None, *, codex_home: pathlib.Path | None = None) -> UsageLimitState | None:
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
    return from_rollout(found) if found is not None else None


def find_session_rollout(
    cwd: pathlib.Path, started_at: float, *, codex_home: pathlib.Path | None = None
) -> pathlib.Path | None:
    root = host_homes.codex_home() if codex_home is None else codex_home
    candidates: list[pathlib.Path] = []
    for path in session_record_paths.codex_rollouts(root):
        try:
            if path.stat().st_mtime < started_at - _MTIME_SLACK_SECONDS:
                continue
            records = _records(path)
            meta = next(records, {})
            payload = meta.get("payload")
            if meta.get("type") != "session_meta" or not isinstance(payload, dict):
                continue
            if payload.get("cwd") != str(cwd) or payload.get("originator") != "codex-tui":
                continue
            if isinstance(payload.get("source"), dict):
                continue
            stamp = datetime.datetime.fromisoformat(payload["timestamp"]).timestamp()

            resumed = stamp < started_at and any(
                record.get("type") == "event_msg"
                and isinstance(record.get("payload"), dict)
                and record["payload"].get("type") == "task_started"
                and datetime.datetime.fromisoformat(record["timestamp"]).timestamp() >= started_at
                for record in records
            )
            if stamp >= started_at or resumed:
                candidates.append(path)
        except OSError, ValueError, KeyError, TypeError:
            continue
    return candidates[0] if len(candidates) == 1 else None

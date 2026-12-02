"""Codexの保存済みロールアウトから、利用上限による停止と解除予定を読む。"""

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

from agent_toolkit._common import display_time, host_homes, session_record_paths
from agent_toolkit._common.claude_usage_limit import RECHECK_SECONDS

_MTIME_SLACK_SECONDS = 60.0
"""起動時刻より前の更新時刻でも開いて判定する幅。

記録内の時刻と更新時刻のずれ（更新時刻の粒度、ネットワークファイルシステムの時計）を吸収する。
"""
_APPEND_GUARD_BYTES = 256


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


def _records(path: pathlib.Path) -> Iterator[dict[str, Any]]:

    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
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
    # 同時に枯渇した窓は、全てが解除される時刻まで待つ。
    if not windows:
        return UsageLimitState(None)
    kinds = {window[1] for window in windows}
    limit_type = "seven_day" if "seven_day" in kinds else None if None in kinds else "five_hour"
    resets = [window[2] for window in windows]
    resets_at = max(value for value in resets if value is not None) if all(value is not None for value in resets) else None
    return UsageLimitState(resets_at, limit_type)


@dataclasses.dataclass
class _RolloutLimits:
    latest: UsageLimitState | None = None
    rate_limits: Any = None

    def accept(self, line: bytes) -> None:
        try:
            record = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            return
        payload = record.get("payload") if isinstance(record, dict) and record.get("type") == "event_msg" else None
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if kind == "token_count":
            self.rate_limits = payload.get("rate_limits")
        elif kind == "task_started":
            self.latest = None
        elif kind == "task_complete":
            error = payload.get("error")
            self.latest = (
                from_rate_limits(self.rate_limits)
                if isinstance(error, dict) and error.get("codex_error_info") == "usage_limit_exceeded"
                else None
            )


def _rollout_stamp(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


class RolloutCursor:
    """同じロールアウトの確定行を保持し、追記を利用上限の判定へ加える。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self._path: pathlib.Path | None = None
        self._stamp: tuple[int, int, int, int, int] | None = None
        self._offset = 0
        self._append_guard = b""
        self._limits = _RolloutLimits()
        self._result: UsageLimitState | None = None

    def read(self, path: pathlib.Path) -> UsageLimitState | None:
        try:
            if path == self._path and _rollout_stamp(path.stat()) == self._stamp:
                return self._result
            with path.open("rb") as stream:
                stamp = _rollout_stamp(os.fstat(stream.fileno()))
                previous = self._stamp
                if path != self._path or previous is None or stamp[:2] != previous[:2] or stamp[2] <= previous[2]:
                    offset, limits, guard = 0, _RolloutLimits(), b""
                else:
                    offset, limits, guard = self._offset, dataclasses.replace(self._limits), self._append_guard
                    # 同じinodeでも切り詰めと再生成が確認の間に進むと、前回より大きくなる。  # pyfltr: allow-comment
                    stream.seek(offset - len(guard))
                    if stream.read(len(guard)) != guard:
                        offset, limits, guard = 0, _RolloutLimits(), b""
                stream.seek(offset)
                result = limits.latest
                while offset < stamp[2] and (line := stream.readline(stamp[2] - offset)):
                    if not line.endswith(b"\n"):
                        # 改行前の完全なJSONは読めるが、その行は次回に続きがないか確かめる。  # pyfltr: allow-comment
                        tentative = dataclasses.replace(limits)
                        tentative.accept(line)
                        result = tentative.latest
                        break
                    limits.accept(line)
                    offset += len(line)
                    guard = (guard + line[-_APPEND_GUARD_BYTES:])[-_APPEND_GUARD_BYTES:]
                    result = limits.latest
        except OSError:
            self._stamp = None
            return None
        self._path, self._stamp, self._offset, self._limits, self._result = path, stamp, offset, limits, result
        self._append_guard = guard
        return result


def from_rollout(path: pathlib.Path, *, cursor: RolloutCursor | None = None) -> UsageLimitState | None:
    return (RolloutCursor() if cursor is None else cursor).read(path)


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

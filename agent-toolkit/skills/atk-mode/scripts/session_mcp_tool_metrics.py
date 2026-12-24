from __future__ import annotations

import collections
import datetime
import json
import math
import statistics
from collections.abc import Callable
from pathlib import Path
from typing import Any

_RESULTS = (
    "success",
    "invalid_input",
    "authorization_denied",
    "cancelled",
    "waiting",
    "quota_exhausted",
    "full",
    "unexpected_error",
    "unknown",
)
_INPUT_ERRORS = ("unknown_tool", "missing_required", "type_mismatch", "other")

_Call = tuple[str, float | None, str | None, int, str | None]
_UNKNOWN_EXCEPTION_TYPE = "不明"


def _statistics(calls: list[_Call]) -> dict[str, Any]:
    latency = sorted(elapsed for _, elapsed, _, _, _ in calls if elapsed is not None)
    counts = collections.Counter(result for result, _, _, _, _ in calls)
    kinds = collections.Counter(kind for _, _, kind, _, _ in calls if kind is not None)
    unexpected = collections.Counter(
        exception_type or _UNKNOWN_EXCEPTION_TYPE for result, _, _, _, exception_type in calls if result == "unexpected_error"
    )
    return {
        "count": len(calls),
        "results": {result: counts[result] for result in _RESULTS},
        "input_errors": {kind: kinds[kind] for kind in _INPUT_ERRORS},
        "unexpected_error_types": dict(sorted(unexpected.items())),
        "calls_with_ignored_fields": sum(1 for _, _, _, ignored, _ in calls if ignored),
        "median_ms": statistics.median(latency) if latency else None,
        "p95_ms": latency[math.ceil(len(latency) * 0.95) - 1] if latency else None,
    }


def measure(
    path: Path,
    since: datetime.datetime,
    until: datetime.datetime,
    week: Callable[[datetime.datetime], str],
    *,
    summarize_period: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    starts: dict[tuple[str, str], tuple[datetime.datetime, str, str]] = {}
    ends: dict[tuple[str, str], tuple[datetime.datetime, str, str, str, float, str | None, int, str | None]] = {}
    oldest: datetime.datetime | None = None
    malformed = unreadable = dropped = 0
    for file in (path.with_suffix(path.suffix + ".1"), path):
        try:
            with file.open("rb") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError
                        moment = datetime.datetime.fromisoformat(row["timestamp"])
                        tool, version, instance, call = (row[key] for key in ("tool", "version", "instance_id", "call_id"))
                        if moment.tzinfo is None or not all(
                            isinstance(value, str) and value for value in (tool, version, instance)
                        ):
                            raise ValueError
                        if isinstance(call, bool) or not isinstance(call, (str, int)):
                            raise ValueError
                        oldest = moment if oldest is None else min(oldest, moment)
                        if since <= moment < until:
                            missed = row.get("dropped", 0)
                            if isinstance(missed, int) and not isinstance(missed, bool) and missed >= 0:
                                dropped += missed
                        if row["phase"] == "start":
                            if since <= moment < until:
                                starts[(instance, str(call))] = (moment, tool, version)
                        elif row["phase"] == "end":
                            if moment >= until or moment < since:
                                continue
                            result, elapsed = row["result"], row["elapsed_ms"]
                            if result not in _RESULTS[:-1] or (
                                isinstance(elapsed, bool)
                                or not isinstance(elapsed, (int, float))
                                or not math.isfinite(elapsed)
                                or elapsed < 0
                            ):
                                raise ValueError
                            kind = row.get("input_error")
                            ignored = row.get("ignored_fields", 0)
                            exception_type = row.get("exception_type")
                            if (
                                (kind is not None and (result != "invalid_input" or kind not in _INPUT_ERRORS))
                                or (isinstance(ignored, bool) or not isinstance(ignored, int) or ignored < 0)
                                or (
                                    exception_type is not None
                                    and (result != "unexpected_error" or not isinstance(exception_type, str))
                                )
                            ):
                                raise ValueError
                            ends[(instance, str(call))] = (
                                moment,
                                tool,
                                version,
                                result,
                                elapsed,
                                kind,
                                ignored,
                                exception_type,
                            )
                        else:
                            raise ValueError
                    except KeyError, UnicodeError, ValueError, TypeError, OverflowError, RecursionError:
                        malformed += 1
        except FileNotFoundError:
            continue
        except OSError:
            unreadable += 1

    values: dict[tuple[str, str, str], list[_Call]] = collections.defaultdict(list)
    for key, (started, tool, version) in starts.items():
        end = ends.get(key)
        matched = end is not None and end[0] >= started and end[1:3] == (tool, version)
        values[(week(started), tool, version)].append(end[3:] if matched else ("unknown", None, None, 0, None))

    rows = []
    by_period: dict[tuple[str, str], list[_Call]] = collections.defaultdict(list)
    for (week_start, tool, version), calls in sorted(values.items()):
        rows.append(
            {
                "kind": "cost-metrics-mcp-tool-call",
                "week": week_start,
                "tool": tool,
                "version": version,
                **_statistics(calls),
            }
        )
        if summarize_period:
            by_period[tool, version].extend(calls)
    for (tool, version), calls in sorted(by_period.items()):
        rows.append(
            {
                "kind": "cost-metrics-mcp-period",
                "since": since.astimezone().isoformat(),
                "until": until.astimezone().isoformat(),
                "tool": tool,
                "version": version,
                "latency_count": sum(elapsed is not None for _, elapsed, _, _, _ in calls),
                **_statistics(calls),
            }
        )
    return rows, {
        "oldest_at": oldest.astimezone().isoformat() if oldest is not None else None,
        "period_start_not_retained": oldest is None or oldest > since,
        "malformed_rows": malformed,
        "unreadable_files": unreadable,
        "dropped_rows_reported": dropped,
        "ends_without_in_period_start": len(ends.keys() - starts.keys()),
    }

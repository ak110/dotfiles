from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from agent_toolkit._atk import launch_refresh, usage_failures
from agent_toolkit._common import antigravity_cli, process_tree, usage_observation
lazy from agent_toolkit._atk import usage_refresh

_ANTIGRAVITY_DURATIONS = {"weekly": 604_800.0, "5h": 18_000.0}


def _antigravity_buckets() -> list[dict[str, Any]] | None:
    """実測（agy 1.5.27、2026-12-10）では1回4〜5秒で、ターンを起動せず利用枠を消費しない。
    pyfltr: allow-comment(外部制約)
    """
    if usage_refresh.refresh_disabled():
        return None
    executable = shutil.which("agy")
    if executable is None:
        return None
    result = process_tree.run_with_timeout(
        [executable, "-p", "/usage", "--output-format=json"],
        env=antigravity_cli.launch_environment(os.environ),
        creationflags=antigravity_cli.CAPTURED_CREATIONFLAGS,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if result.returncode:
        if usage_failures.antigravity_sign_in_lost(result.stderr):
            raise usage_failures.SignInError("Antigravityにログインしていない")
        raise ValueError(f"Antigravityの利用枠を取得できません（終了{result.returncode}）")
    report = json.loads(result.stdout)
    command = report.get("command") if isinstance(report, dict) and report.get("status") == "SUCCESS" else None
    data = command.get("data") if isinstance(command, dict) and command.get("name") == "usage" else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError("Antigravityの構造化利用枠を取得できません")
    buckets = []
    for group in groups:
        name = usage_refresh.text_value(group.get("name")) if isinstance(group, dict) else None
        items = group.get("buckets") if name else None
        if not isinstance(items, list):
            continue
        models = antigravity_cli.group_models(usage_refresh.text_value(group.get("description")) or "")
        for item in items:
            if (
                not isinstance(item, dict)
                or not (bucket_id := usage_refresh.text_value(item.get("id")))
                or not (window := usage_refresh.text_value(item.get("window")))
                or not (label := usage_refresh.text_value(item.get("name")))
            ):
                continue
            fraction = item.get("remaining_fraction")
            in_range = isinstance(fraction, (int, float)) and 0 <= fraction <= 1
            remaining = usage_refresh.bounded_number(fraction, 1) if in_range else None
            reset = item.get("reset_time")
            try:
                resets_at = usage_refresh.timestamp_value(reset) if isinstance(reset, str) else None
            except OverflowError, OSError:
                resets_at = None
            buckets.append(
                {
                    "id": bucket_id,
                    "window": window,
                    "group": name,
                    "models": models,
                    "name": label,
                    "disabled": item.get("disabled") is True,
                    "remaining_fraction": remaining,
                    "resets_at": resets_at if resets_at and resets_at > 0 else None,
                }
            )
    if groups and not buckets:
        raise ValueError("Antigravityの利用枠に表示できる項目がありません")
    return buckets


def _quota_windows(buckets: list[dict[str, Any]]) -> list[usage_observation.QuotaWindow]:
    now = time.time()
    return [
        usage_observation.QuotaWindow(
            "agy",
            antigravity_cli.USAGE_ACCOUNT,
            bucket["id"],
            None
            if bucket["disabled"] or bucket["remaining_fraction"] is None
            else usage_refresh.bounded_number((1 - bucket["remaining_fraction"]) * 100, 100),
            bucket["resets_at"],
            now,
            duration_seconds=_ANTIGRAVITY_DURATIONS.get(bucket["window"]),
            group=",".join(bucket["models"]) or None,
            limit_name=bucket["group"],
        )
        for bucket in buckets
    ]


def read_antigravity_usage() -> list[dict[str, Any]]:
    try:
        buckets = _antigravity_buckets() or []
    except (OSError, ValueError, subprocess.TimeoutExpired, process_tree.ReclaimError) as error:
        usage_refresh.record_antigravity_failure(error)
        raise
    usage_refresh.record_antigravity_failure(None)
    windows = _quota_windows(buckets)
    usage_refresh.store_windows(windows)
    starts = [window.get("started_at") for window in usage_observation.with_starts(windows)]
    return [
        {key: bucket[key] for key in ("group", "name", "remaining_fraction", "resets_at")}
        | ({} if window.duration_seconds is None else {"duration_seconds": window.duration_seconds})
        | ({} if start is None else {"started_at": start})
        for bucket, window, start in zip(buckets, windows, starts, strict=True)
    ]


def refresh_antigravity() -> list[usage_observation.QuotaWindow]:
    windows = _quota_windows(_antigravity_buckets() or [])
    usage_refresh.store_windows(windows)
    return windows


def antigravity_exhausted_until(model: str | None, *, now: float) -> float | None:
    if not model:
        return None

    def exhausted() -> list[usage_observation.StoredWindow]:
        return [
            window
            for window in usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)
            if antigravity_cli.in_group(model, window)
            and isinstance(used := window.get("used_percent"), (int, float))
            and used >= 100
            and isinstance(reset := window.get("resets_at"), (int, float))
            and reset > now
        ]

    windows = exhausted()
    # 起動の失敗から記録した枠は`/usage`に含まれず、取り直しても観測の時刻が変わらない。
    # pyfltr: allow-comment(外部制約)
    fetched = [window for window in windows if window["window_id"] != antigravity_cli.THIRD_PARTY_LIMIT_WINDOW]
    if (
        fetched
        and min(float(window.get("observed_at") or 0.0) for window in fetched) < now - usage_observation.FRESH_SECONDS
        and launch_refresh.refresh_for_launch("agy", refresh_antigravity)
    ):
        windows = exhausted()
    return max((float(window["resets_at"]) for window in windows if window["resets_at"] is not None), default=None)

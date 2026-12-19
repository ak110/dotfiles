"""agyの利用枠を`agy -p /usage`で取得し、観測として保存する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any

from agent_toolkit._atk import launch_refresh
from agent_toolkit._common import antigravity_cli, process_tree, usage_observation
lazy from agent_toolkit._atk import usage_refresh

_ANTIGRAVITY_DURATIONS = {"weekly": 604_800.0, "5h": 18_000.0}


def _antigravity_buckets() -> list[dict[str, Any]] | None:
    """`agy -p /usage`の系統ごとの枠を返す。agyがない時と取得を止めた環境ではNoneを返す。  pyfltr: allow-comment

    実測（agy 1.5.27、2026-12-10）では1回4〜5秒で、ターンを起動せず利用枠を消費しない。  pyfltr: allow-comment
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


def read_antigravity_usage() -> list[dict[str, Any]]:
    buckets = _antigravity_buckets()
    return [{key: bucket[key] for key in ("group", "name", "remaining_fraction", "resets_at")} for bucket in buckets or ()]


def refresh_antigravity() -> list[usage_observation.QuotaWindow]:
    """agyの利用枠を取得し、engine`agy`の観測として保存する。agyがなければ何もしない。  pyfltr: allow-comment

    系統名を`limit_name`、系統に属するモデル名を`group`（`,`区切り）、枠の識別子を`window_id`に置く。
    """
    buckets = _antigravity_buckets()
    if not buckets:
        return []
    now = time.time()
    windows = [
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
    usage_refresh.store_windows(windows)
    return windows


def antigravity_exhausted_until(model: str | None, *, now: float) -> float | None:
    """`model`の系統に残量0%で解除が未来の枠があれば、その解除時刻（複数なら最も遅いもの）を返す。  pyfltr: allow-comment

    観測のないモデルと系統の分からないモデルはNoneを返し、起動を試させる。
    該当する観測が`usage_observation.FRESH_SECONDS`より古ければ、早い回復を見落とさないよう`launch_refresh.refresh_for_launch`で取り直してから判定する。
    """
    if not model:
        return None

    def exhausted() -> list[usage_observation.StoredWindow]:
        return [
            window
            for window in usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)
            if model in str(window.get("group") or "").split(",")
            and isinstance(used := window.get("used_percent"), (int, float))
            and used >= 100
            and isinstance(reset := window.get("resets_at"), (int, float))
            and reset > now
        ]

    windows = exhausted()
    if (
        windows
        and min(float(window.get("observed_at") or 0.0) for window in windows) < now - usage_observation.FRESH_SECONDS
        and launch_refresh.refresh_for_launch("agy", refresh_antigravity)
    ):
        windows = exhausted()
    return max((float(window["resets_at"]) for window in windows if window["resets_at"] is not None), default=None)

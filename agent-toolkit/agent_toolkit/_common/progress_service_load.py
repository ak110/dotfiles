from __future__ import annotations

import pathlib
from collections.abc import Mapping

from agent_toolkit._common import runtime_environment, service_distribution, service_load
from agent_toolkit._common.display_time import format_display_time


def current_directory(environment: Mapping[str, str]) -> pathlib.Path:
    caller = runtime_environment.CallerContext(environment, pathlib.Path.cwd())
    return service_distribution.scoped_namespace(
        service_distribution.normal_namespace(caller), environment.get(service_distribution.SCOPE_ENV)
    )


def format_window(row: service_load.Window) -> str:
    ended = format_display_time(row.ended_at, seconds=True)
    cpu = "未計測" if row.cpu_seconds is None else f"{row.cpu_seconds:.4g}秒"
    counts = _service_io_pair(row.read_count, row.write_count, "回")
    sizes = _service_io_pair(row.read_bytes, row.write_bytes, "B")
    status = row.status()
    tag = {
        "unmeasured": "未計測",
        "quiet": "0イベント",
        "quiet_excessive": "0イベントで過大",
        "normal": "正常",
        "excessive": "過大",
    }.get(status, "未確認")
    metrics = "、".join(row.exceeded_metrics())
    reaped = ""
    if row.unattributed_read_bytes is not None or row.reaped_cpu_seconds is not None:
        reaped_cpu = "未計測" if row.reaped_cpu_seconds is None else f"{row.reaped_cpu_seconds:.4g}秒"
        reaped_sizes = _service_io_pair(row.unattributed_read_bytes, row.unattributed_write_bytes, "B")
        reaped_counts = (
            ""
            if row.unattributed_read_count is None and row.unattributed_write_count is None
            else _service_io_pair(row.unattributed_read_count, row.unattributed_write_count, "回") + "・"
        )
        reaped = f"、回収した子のCPU {reaped_cpu}、未帰属（子か終了したスレッド）の読み/書き {reaped_counts}{reaped_sizes}"
    return (
        f"区間{row.sequence}（{ended}までの{row.elapsed_seconds:.4g}秒、{tag}）: "
        f"稼働担当最大{row.active_agents_peak}、イベント{row.events}、CPU {cpu}、"
        f"I/O 読み/書き {counts}・{sizes}（{row.io_source or '未計測'}）"
        + reaped
        + (f"、注意線超過: {metrics}" if metrics else "")
    )


def _service_io_pair(read: int | None, written: int | None, unit: str) -> str:
    return "/".join("未計測" if value is None else f"{value}{unit}" for value in (read, written))

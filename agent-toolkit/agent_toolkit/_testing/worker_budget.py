"""最外側のpytestが起動するxdistのworker数を、ホストの論理CPU数と共有の実行枠の数から決める。  pyfltr: allow-comment

共有の実行枠の数だけpytestが同時に動き、それぞれが`-n`の固定値のworkerを起動すると、
論理CPU数の少ないホストでは検証だけでCPUが飽和する（2026年12月7日のeuryale、6CPUで枠2×worker 4）。
担当（Claude CodeのCLI）とagents_server・`atk serve`の常時の消費と、少数の試験専用の枠（`short_pytest.MAX_CPUS`）の分を残し、
残りを枠の数で分ける。
"""

from __future__ import annotations

import collections.abc
import os

from pyfltr.command import execution_slot

from agent_toolkit._common import short_pytest

# 2026年12月7日のeuryaleの60秒の標本で計約1.45CPU。  pyfltr: allow-comment
# 内訳はCLI 16プロセス0.82、agents_server 0.29、`atk serve` 0.13、その他0.21。  pyfltr: allow-comment
RESERVED_CPUS = 2


def worker_limit(environ: collections.abc.Mapping[str, str], cpus: int | None, slots: int) -> int | None:
    """xdistのworker数の上限を返す。上限を掛けない場合は`None`を返す。  pyfltr: allow-comment

    GitHub ActionsのCIは専有のランナーで動くため、`pyproject.toml`の固定値をそのまま使う。
    """
    if environ.get("GITHUB_ACTIONS") == "true":
        return None
    return max(1, ((cpus or 1) - RESERVED_CPUS - short_pytest.MAX_CPUS) // max(1, slots))


def host_worker_limit() -> int | None:
    try:
        slots = execution_slot.slot_count()
    except ValueError:
        slots = execution_slot.DEFAULT_SLOTS
    return worker_limit(os.environ, os.cpu_count(), slots)

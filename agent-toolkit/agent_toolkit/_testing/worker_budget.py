"""最外側のpytestが起動するxdistのワーカー数を、ホストの論理CPU数と共有の実行枠の数から決める。
共有の実行枠の数だけpytestが同時に動き、それぞれが`-n`の固定値のワーカーを起動すると、論理CPU数の少ないホストでは検証だ
けでCPUが飽和する（2026年12月7日のeuryale、6CPUで枠2×ワーカー4）。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections.abc
import os

from pyfltr.command import execution_slot

from agent_toolkit._agents_server import admission
from agent_toolkit._atk import status_resources
from agent_toolkit._common import short_pytest

# 2026年12月7日のeuryaleの60秒の標本で計約1.45CPU。
# 内訳はCLI 16プロセス0.82、agents_server 0.29、`atk serve` 0.13、その他0.21。 pyfltr: allow-comment(判断の理由)
RESERVED_CPUS = 2

HALVED = 2
"""画面の試験と、CPUが足りない間の試験は、ワーカーをこの数で割る。
画面の試験のワーカーは1つで、Python・Playwrightのドライバー・Chromiumの3種類が動く。
CPUが足りない間は、ワーカーを増やしても待つプロセスが増える分が大きい。
値はdocs/development/design-packages.md「テストの実行環境の隔離」の測定から決めた。
pyfltr: allow-comment(判断の理由)
"""


SATURATED_LOAD_FACTOR = 1.0
"""1分の負荷平均が論理CPU数のこの倍率に届いたら、CPUが足りないとみなす。
新しい担当の起動を断る線（`admission.LOAD_FACTOR`）と同じ1.5倍にしていた時は、ホストの負荷平均を論理CPU数以下に収める
目標を超えても、1.5倍までは試験がワーカーを減らさなかった（2026年12月26日のeuryaleで、1時間のうち22分）。
pyfltr: allow-comment(判断の理由)
"""


def worker_limit(
    environ: collections.abc.Mapping[str, str],
    cpus: int | None,
    slots: int,
    *,
    browser: bool = False,
    load: tuple[float, int] | None = None,
) -> int | None:
    if environ.get("GITHUB_ACTIONS") == "true":
        return None
    share = ((cpus or 1) - RESERVED_CPUS - short_pytest.MAX_CPUS) // max(1, slots)
    saturated = load is not None and load[0] >= SATURATED_LOAD_FACTOR * load[1]
    return max(1, share // (HALVED if browser or saturated else 1))


def host_worker_limit(*, browser: bool = False) -> int | None:
    try:
        slots = execution_slot.slot_count()
    except ValueError:
        slots = execution_slot.DEFAULT_SLOTS
    load = status_resources.load_pressure() if admission.gates_load() else None
    return worker_limit(os.environ, os.cpu_count(), slots, browser=browser, load=load)

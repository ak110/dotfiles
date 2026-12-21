from __future__ import annotations

import itertools
import json
import pathlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, PositiveInt, ValidationError

INTERVAL_SECONDS = 300
HISTORY_SIZE = 9
MAX_AGE_SECONDS = INTERVAL_SECONDS * (HISTORY_SIZE - 1)
FILE_SUFFIX = ".load.json"
_MAX_FILE_BYTES = 16 * 1024

type Status = Literal["unmeasured", "generation_changed", "normal", "quiet", "excessive", "quiet_excessive"]
type IOSource = Literal["linux_syscalls", "windows_transfers"]
type Counter = Annotated[int, Field(ge=0, lt=2**64)]


class Breakdown(BaseModel):
    model_config = ConfigDict(strict=True)

    main_cpu_ns: Counter | None = None
    calls: dict[str, Counter] = Field(default_factory=dict)
    targets: dict[str, Counter] = Field(default_factory=dict)
    cpu_ns: dict[str, Counter] = Field(default_factory=dict)
    incomplete: dict[str, Counter] = Field(default_factory=dict)
    # スレッドの種類別と、CPUを使った時点の関数別のCPU（1秒ごとの標本）。旧形式では空。  pyfltr: allow-comment
    thread_cpu_ns: dict[str, Counter] = Field(default_factory=dict)
    site_cpu_ns: dict[str, Counter] = Field(default_factory=dict)
    # 接続ごとのスレッドと1秒ごとの標本が数えた読み取り（rchar・syscr）。旧形式では空。  pyfltr: allow-comment
    thread_read_bytes: dict[str, Counter] = Field(default_factory=dict)
    thread_read_count: dict[str, Counter] = Field(default_factory=dict)
    site_read_bytes: dict[str, Counter] = Field(default_factory=dict)
    site_read_count: dict[str, Counter] = Field(default_factory=dict)
    # 未帰属の内訳。子は「コマンド名<起動した関数>」別の回数、`child_starts`は起動した関数別の数。  pyfltr: allow-comment
    # 旧形式では空。未帰属からこれらと`thread_read_count`の同じ種類を引いた残りが、説明できない分になる。  pyfltr: allow-comment
    thread_write_count: dict[str, Counter] = Field(default_factory=dict)
    child_read_count: dict[str, Counter] = Field(default_factory=dict)
    child_write_count: dict[str, Counter] = Field(default_factory=dict)
    child_starts: dict[str, Counter] = Field(default_factory=dict)
    # 接続元の実行ファイル名と要求の種類ごとの接続数。旧形式では空。  pyfltr: allow-comment
    origins: dict[str, Counter] = Field(default_factory=dict)


class Window(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    sequence: PositiveInt
    started_at: NonNegativeFloat
    ended_at: NonNegativeFloat
    elapsed_seconds: PositiveFloat
    cpu_seconds: NonNegativeFloat | None
    io_source: IOSource | None
    read_count: Counter | None
    write_count: Counter | None
    read_bytes: Counter | None
    write_bytes: Counter | None
    active_agents_peak: Counter
    events: Counter
    breakdown: Breakdown | None = None
    # 回収した子のCPUと、子の回収があった区間で子と終了したスレッドに分けられない読み書き。判定に含めない。pyfltr: allow-comment
    reaped_cpu_seconds: NonNegativeFloat | None = None
    unattributed_read_bytes: Counter | None = None
    unattributed_write_bytes: Counter | None = None
    unattributed_read_count: Counter | None = None
    unattributed_write_count: Counter | None = None

    def exceeded_metrics(self) -> tuple[str, ...]:
        # 担当と入力に比例する仕事を許し、周期だけで消費が目立つ区間も判定対象にする。pyfltr: allow-comment
        seconds = self.elapsed_seconds
        events, agents = self.events, self.active_agents_peak
        cpu_limit = seconds * (0.10 + 0.005 * agents) + 0.01 * events
        count_limit = seconds * (150 + 25 * agents) + 16 * events
        bytes_limit = seconds * (4 * 1024**2 + 512 * 1024 * agents) + 256 * 1024 * events
        metrics = []
        if self.cpu_seconds is not None and self.cpu_seconds > cpu_limit:
            metrics.append("CPU")
        if sum(value for value in (self.read_count, self.write_count) if value is not None) > count_limit:
            metrics.append("I/O回数")
        if sum(value for value in (self.read_bytes, self.write_bytes) if value is not None) > bytes_limit:
            metrics.append("I/O量")
        return tuple(metrics)

    def status(self) -> Status:
        if self.exceeded_metrics():
            return "excessive" if self.events else "quiet_excessive"
        if None in (self.cpu_seconds, self.read_count, self.write_count, self.read_bytes, self.write_bytes, self.io_source):
            return "unmeasured"
        return "normal" if self.events else "quiet"


class Snapshot(BaseModel):
    model_config = ConfigDict(strict=True)

    schema_version: Literal[1]
    generation: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
    process: Annotated[str, Field(pattern=r"^\d{1,20}:\d{1,24}$")]
    windows: Annotated[list[Window], Field(max_length=HISTORY_SIZE)]

    def serialize(self) -> str:
        """旧版の読取上限を超える場合は、負荷判定に使わない内訳だけを古い順に省く。  pyfltr: allow-comment"""
        data = self.model_dump_json()
        for row in self.windows:
            if len(data.encode()) <= _MAX_FILE_BYTES:
                break
            row.breakdown = None
            data = self.model_dump_json()
        return data


def read_current(directory: pathlib.Path, *, now: float) -> tuple[Status, Snapshot | None]:
    # 旧配布と共存するため、読取側はロックファイルも世代索引も作らない。pyfltr: allow-comment
    boundary: Status = "unmeasured"
    try:
        registry = json.loads((directory / "generations.json").read_bytes())
        if not isinstance(registry, dict) or registry.get("schema") != 1:
            return "unmeasured", None
        generation = registry["current"]
        entry = registry["generations"][generation]
        process = entry["process"]
        if entry["ready"] is not True or entry.get("retired"):
            return "unmeasured", None
        boundary = "generation_changed" if entry.get("handover_source") else "unmeasured"
        key = Snapshot(schema_version=1, generation=generation, process=process, windows=[])
        with (directory / (key.generation + FILE_SUFFIX)).open("rb") as handle:
            raw = handle.read(_MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return boundary, None
    except OSError, ValueError, TypeError, KeyError:
        return "unmeasured", None
    if len(raw) > _MAX_FILE_BYTES:
        return "unmeasured", None
    try:
        sample = Snapshot.model_validate_json(raw)
    except ValidationError:
        return "unmeasured", None
    if (sample.generation, sample.process) != (key.generation, key.process):
        return "generation_changed", None
    if any(previous.sequence >= row.sequence for previous, row in itertools.pairwise(sample.windows)):
        return "unmeasured", None
    fresh = [row for row in sample.windows if row.started_at < row.ended_at and 0 <= now - row.ended_at <= MAX_AGE_SECONDS]
    if not fresh:
        return "unmeasured", None
    return fresh[-1].status(), sample.model_copy(update={"windows": fresh})

from __future__ import annotations

import dataclasses
import enum
import json
import pathlib
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from agent_toolkit._atk.loop.supervisor_records import DELIVERY_DEADLINE_SECONDS
from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._common import file_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

FILE = "periodic.json"
INTERVAL_SECONDS = 1800.0


class Scope(enum.Enum):
    PLACE = "place"
    REPOSITORY = "repository"
    PUBLISHING = "publishing"
    PUBLISHING_OR_PRESSED = "publishing_or_pressed"


@dataclasses.dataclass(frozen=True)
class Job:
    key: str
    scope: Scope
    interval: float = INTERVAL_SECONDS
    command: bool = True
    timeout: float | None = None
    new_work: bool = True


JOBS: tuple[Job, ...] = (
    Job("dotfiles-update", Scope.PLACE, new_work=False),
    Job("alerts", Scope.REPOSITORY),
    Job("publication", Scope.REPOSITORY, new_work=False),
    Job("queue", Scope.PLACE),
    Job("reviews", Scope.REPOSITORY, 3600),
    Job("report", Scope.PLACE, new_work=False),
    Job("notices", Scope.PLACE, new_work=False),
    Job("operations", Scope.PLACE, 3 * 3600),
    Job("glatasks", Scope.PUBLISHING, 6 * 3600),
    Job("followup", Scope.REPOSITORY, 7 * 24 * 3600),
    Job("upstream", Scope.REPOSITORY, 24 * 3600),
    Job("dependency-update", Scope.REPOSITORY, timeout=7500),
    Job("session-review", Scope.PLACE, 3600),
    Job("efficiency", Scope.PUBLISHING_OR_PRESSED, 24 * 3600, command=False),
)
KEYS = tuple(job.key for job in JOBS)
EFFICIENCY_JOB = "efficiency"
PRESSED_EFFICIENCY_SECONDS = 6 * 3600.0
"""2026年12月16日は、17:12の点検の後に枠が尽きる見込みになったが、次の期日は翌日の17:12で、ユーザーに指摘されるまで消費
の偏りに気付けなかった。 pyfltr: allow-comment(判断の理由)
"""
INTAKE_JOBS = frozenset({"queue", EFFICIENCY_JOB})


def is_new_work(key: str) -> bool:
    return any(job.new_work for job in JOBS if job.key == key)


def timeout_of(key: str, default: float) -> float:
    return next((job.timeout for job in JOBS if job.key == key and job.timeout is not None), default)


def interval_text(keys: list[str]) -> str:
    minutes = sorted({int(job.interval // 60) for job in JOBS if job.key in keys})
    return "・".join(f"{value}分" for value in minutes) + "後"


@dataclasses.dataclass(frozen=True)
class Due:
    job: Job
    last: float | None
    standalone_at: float | None

    @property
    def standalone(self) -> bool:
        return self.standalone_at is not None


def due_jobs(
    done: Mapping[str, float],
    sent: Mapping[str, float],
    origin: float | None,
    in_flight: Iterable[Mapping[str, float | None]],
    now: float,
    *,
    pressed: Callable[[], bool] = lambda: False,
    publishing: Callable[[], bool],
    draining: bool = False,
) -> list[Due]:
    flights = list(in_flight)
    first = origin if origin is not None else now
    due = []
    here: list[bool] = []

    def publishing_here() -> bool:
        if not here:
            here.append(publishing())
        return here[0]

    for job in JOBS:
        if draining and job.new_work:
            continue
        if job.scope is Scope.PUBLISHING and not publishing_here():
            continue
        last = done.get(job.key)
        if any(job.key in flight and flight[job.key] == last for flight in flights):
            continue
        delivered = sent.get(job.key)
        since = last if last is not None else (first if delivered is None else None)
        interval = job.interval
        if job.scope is Scope.PUBLISHING_OR_PRESSED and not publishing_here():
            if since is not None and now - since < PRESSED_EFFICIENCY_SECONDS or not pressed():
                continue
            interval = PRESSED_EFFICIENCY_SECONDS
        elif job.key == EFFICIENCY_JOB and since is not None and PRESSED_EFFICIENCY_SECONDS <= now - since < interval:
            interval = PRESSED_EFFICIENCY_SECONDS if pressed() else interval
        if since is not None and now - since < interval:
            continue
        thresholds = [since + interval] if since is not None else []
        if delivered is not None and not (last is not None and delivered <= last):
            thresholds.append(delivered + interval)
        standalone_at = max(thresholds) + DELIVERY_DEADLINE_SECONDS
        due.append(Due(job, last, standalone_at if now >= standalone_at else None))
    return due


def read(directory: pathlib.Path) -> dict[str, float]:
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    done, _ = _parse(raw)
    return done


def read_observed(directory: pathlib.Path) -> dict[str, float] | None:
    path = directory / FILE
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    done, complete = _parse(raw)
    return done if complete else None


def _parse(raw: object) -> tuple[dict[str, float], bool]:
    if not isinstance(raw, dict):
        return {}, False
    done: dict[str, float] = {}
    complete = True
    for key in KEYS:
        if key not in raw:
            continue
        item: Any = raw[key]
        at = item.get("at") if isinstance(item, dict) else None
        if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= at <= 8.64e12:
            done[key] = float(at)
        else:
            complete = False
    return done, complete


def efficiency_wi(directory: pathlib.Path) -> str | None:
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    item = raw.get("efficiency")
    wi = item.get("wi") if isinstance(item, dict) else None
    return wi if isinstance(wi, str) and wi else None


def record(
    directory: pathlib.Path,
    session_id: str | None,
    keys: list[str],
    at: float | None = None,
    *,
    wi: str | None = None,
) -> None:
    if state_file.current(directory, session_id) is None:
        raise ValueError(Check.OWNER.explain("定期の仕事の記録は現在のオーケストレーターのセッションから行う"))
    unknown = [key for key in keys if key not in KEYS]
    if unknown or not keys:
        raise ValueError(Check.MISTAKE.explain(f"定期の仕事の名前は{'・'.join(KEYS)}のどれかを指定する"))
    if wi is not None:
        if "efficiency" not in keys:
            raise ValueError(Check.MISTAKE.explain("--wiはefficiencyの記録と一緒に指定する"))
        if not wi or "/" in wi or "\\" in wi:
            raise ValueError(Check.MISTAKE.explain("--wiにはWIのファイル名を指定する"))
    stamp = time.time() if at is None else at
    entries: dict[str, dict[str, Any]] = {key: {"at": stamp, "session_id": session_id} for key in keys}
    if wi is not None:
        entries[EFFICIENCY_JOB]["wi"] = wi
    _write(directory, entries)


def record_command(directory: pathlib.Path, key: str, at: float) -> None:
    _write(directory, {key: {"at": at}})


def _write(directory: pathlib.Path, entries: Mapping[str, Mapping[str, Any]]) -> None:
    lock_path = directory / "periodic.lock"
    with file_lock.locked(lock_path):
        try:
            current = json.loads((directory / FILE).read_text(encoding="utf-8"))
        except FileNotFoundError, ValueError:
            current = {}
        if not isinstance(current, dict):
            current = {}
        current.update(entries)
        atomic_write(directory / FILE, json.dumps(current, ensure_ascii=False))

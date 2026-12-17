"""オーケストレーターへ期日で渡す定期の仕事と、オーケストレーターが記録する前回の実施時刻。  pyfltr: allow-comment

期日は起こしの間隔と分け、仕事ごとに前回の実施（オーケストレーターの記録）から数える。
点検報告は`judgment report`、ほかの仕事は`periodic-done`で`periodic.json`へ書き、スーパーバイザーは読むだけにする。
スーパーバイザーの`state.json`と分けるのは、スーパーバイザーとオーケストレーターが同じファイルを書き合って更新を失わないためである。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from agent_toolkit._atk.loop import state_file
from agent_toolkit._atk.loop.supervisor_records import DELIVERY_DEADLINE_SECONDS
from agent_toolkit._common import file_lock
from agent_toolkit._common.atomic_file import atomic_write

FILE = "periodic.json"
INTERVAL_SECONDS = 1800.0
"""定期の仕事の既定の間隔。  pyfltr: allow-comment"""
GROUP_SECONDS = 600.0
"""期日の仕事を渡す伝言へ、期日まで残りこの時間以内の既定の間隔の仕事も含める。  pyfltr: allow-comment

仕事ごとに記録の時刻がずれると、1回で済む点検が別々の起こしに分かれ、そのたびに会話全体を読み直すためである。
"""


@dataclasses.dataclass(frozen=True)
class Job:
    key: str
    interval: float = INTERVAL_SECONDS


JOBS: tuple[Job, ...] = (
    Job("dotfiles-update"),
    Job("alerts"),
    Job("publication"),
    Job("queue"),
    Job("report"),
    Job("operations", 3 * 3600),
    Job("glatasks", 12 * 3600),
    Job("followup", 24 * 3600),
    Job("efficiency", 24 * 3600),
)
KEYS = tuple(job.key for job in JOBS)
EFFICIENCY_JOB = "efficiency"
PRESSED_EFFICIENCY_SECONDS = 6 * 3600.0
"""Claudeの週次枠が新規の起動を止めているか、リセット前に尽きる見込みの間の、効率の点検の間隔。  pyfltr: allow-comment

2026年12月16日は、17:12の点検の後に枠が尽きる見込みになったが、次の期日は翌日の17:12で、ユーザーに指摘されるまで消費の偏りに気付けなかった。
"""
SHORTFALL_JOB = "queue"
"""処理量が目標に届かない時に、実績と工程別の所要を添える仕事。  pyfltr: allow-comment"""


def interval_text(keys: list[str]) -> str:
    """指定した仕事の次の期日までの間隔を表示用の文にする。  pyfltr: allow-comment"""
    minutes = sorted({int(job.interval // 60) for job in JOBS if job.key in keys})
    return "・".join(f"{value}分" for value in minutes) + "後"


@dataclasses.dataclass(frozen=True)
class Due:
    """期日を過ぎた定期の仕事。  pyfltr: allow-comment

    `standalone_at`は、他の契機を待つ時間（`DELIVERY_DEADLINE_SECONDS`）を期日に足した、単独でも起こす時刻である。
    単独で起こさない間はNone。
    """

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
    group: float = 0.0,
    pressed: Callable[[], bool] = lambda: False,
) -> list[Due]:
    """期日を過ぎた定期の仕事と、単独でも起こす時刻。

    スーパーバイザーの配送と`snapshot`の監査の読み取りが同じ定義で判定するための計算。
    期日はオーケストレーターが記録した前回の実施（`done`）から数え、一度も記録も配送もしていない仕事は
    最初のオーケストレーターの起動（`origin`、未定なら`now`）から数える。
    配送の成否を照会中の伝言（`in_flight`）が同じ前回の実施で運ぶ仕事は除く。
    記録がないまま届け済み（`sent`）の仕事は、期日を過ぎたまま未実施なので他の契機の伝言には毎回含めるが、
    単独では配送から間隔ごとに1回だけ起こし直す（オーケストレーターが記録しないまま起こし続けないため）。
    単独で起こすのは、期日から`DELIVERY_DEADLINE_SECONDS`の間に他の契機の伝言がなかった時だけにする。
    `group`は、既定の間隔の仕事を期日よりこの秒数だけ早く含める（伝言へまとめる時だけ渡す。単独で起こす時刻は変えない）。
    `pressed`が真の間は、効率の点検の間隔を`PRESSED_EFFICIENCY_SECONDS`にする（結果で期日が変わりうる時だけ呼ぶ）。
    pyfltr: allow-comment
    """
    flights = list(in_flight)
    first = origin if origin is not None else now
    due = []
    for job in JOBS:
        last = done.get(job.key)
        if any(job.key in flight and flight[job.key] == last for flight in flights):
            continue
        delivered = sent.get(job.key)
        since = last if last is not None else (first if delivered is None else None)
        lead = group if job.interval == INTERVAL_SECONDS else 0.0
        interval = job.interval
        if job.key == EFFICIENCY_JOB and since is not None and PRESSED_EFFICIENCY_SECONDS <= now - since < interval:
            interval = PRESSED_EFFICIENCY_SECONDS if pressed() else interval
        if since is not None and now - since < interval - lead:
            continue
        thresholds = [since + interval] if since is not None else []
        if delivered is not None and not (last is not None and delivered <= last):
            thresholds.append(delivered + interval)
        standalone_at = max(thresholds) + DELIVERY_DEADLINE_SECONDS
        due.append(Due(job, last, standalone_at if now >= standalone_at else None))
    return due


def read(directory: pathlib.Path) -> dict[str, float]:
    """仕事ごとの前回の実施時刻（epoch秒）。

    読めない記録と不正な値はないものとして扱い、次の起こしで渡し直す。  pyfltr: allow-comment
    """
    try:
        raw = json.loads((directory / FILE).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    done, _ = _parse(raw)
    return done


def read_observed(directory: pathlib.Path) -> dict[str, float] | None:
    """`read`と同じ値。ただし記録があるのに読めない時と、記録のある仕事の実施時刻が不正なときは、初回の記録なし（空）と区別してNoneを返す。

    監査の読み取りが、実施の記録を観測できないときに未配送と誤認しないため。  pyfltr: allow-comment
    """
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
    """有効な実施時刻と、記録のある仕事がすべて有効だったか。  pyfltr: allow-comment"""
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
    """直近の効率の点検（`efficiency`）でつないだWIのファイル名。未記録・読取不能はNone。  pyfltr: allow-comment"""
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
    """現在のオーケストレーターが、済ませた仕事の実施時刻を記録する。  pyfltr: allow-comment

    他の会話からは記録を変えずに失敗する。
    """
    if state_file.current(directory, session_id) is None:
        raise ValueError("定期の仕事の記録は現在のオーケストレーターの会話から行う")
    unknown = [key for key in keys if key not in KEYS]
    if unknown or not keys:
        raise ValueError(f"定期の仕事の名前は{'・'.join(KEYS)}のどれかを指定する")
    if wi is not None:
        if "efficiency" not in keys:
            raise ValueError("--wiはefficiencyの記録と一緒に指定する")
        if not wi or "/" in wi or "\\" in wi:
            raise ValueError("--wiにはWIのファイル名を指定する")
    stamp = time.time() if at is None else at
    lock_path = directory / "periodic.lock"
    with lock_path.open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            try:
                current = json.loads((directory / FILE).read_text(encoding="utf-8"))
            except FileNotFoundError, ValueError:
                current = {}
            if not isinstance(current, dict):
                current = {}
            for key in keys:
                entry: dict[str, Any] = {"at": stamp, "session_id": session_id}
                if key == "efficiency" and wi is not None:
                    entry["wi"] = wi
                current[key] = entry
            atomic_write(directory / FILE, json.dumps(current, ensure_ascii=False))
        finally:
            file_lock.release_lock(handle)

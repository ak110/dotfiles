"""期日で進める定期の仕事と、前回の実施時刻の記録。  pyfltr: allow-comment

期日は起こしの間隔と分け、仕事ごとに前回の実施から数える。
コマンドの仕事（`Job.command`）はスーパーバイザーが期日に動かし（`supervisor_commands.py`）、終わりに実施を記録する。
オーケストレーターの仕事は`periodic-done`が記録する。どちらも`periodic.lock`の中で`periodic.json`を更新し、互いの記録を失わない。
"""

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
"""定期の仕事の既定の間隔。  pyfltr: allow-comment"""


class Scope(enum.Enum):
    """process-loopが2か所以上で動く時に、定期の仕事を行う場所。仕事を足す時に必ず決める。  pyfltr: allow-comment"""

    PLACE = "place"
    """場所ごとの状態（その場所の稼働版・レーン・観測元・キューの見え方）を扱い、どの場所でも行う。  pyfltr: allow-comment"""
    REPOSITORY = "repository"
    """どの場所でも動き、リポジトリごとの処置は、そのリポジトリの公開担当（`publication_scope.responsible`）だけが行う。

    pyfltr: allow-comment
    """
    PUBLISHING = "publishing"
    """全体で1回でよく、公開担当の場所（`publication_scope.publishing_place`）だけが行う。  pyfltr: allow-comment"""
    PUBLISHING_OR_PRESSED = "publishing_or_pressed"
    """公開担当の場所は全体について行い、ほかの場所はClaudeの週の利用枠が尽きる見込みの間だけ、その利用枠の使い方について行う。

    pyfltr: allow-comment
    """


@dataclasses.dataclass(frozen=True)
class Job:
    key: str
    scope: Scope
    interval: float = INTERVAL_SECONDS
    command: bool = True
    """スーパーバイザーがコマンドで進め、判断が要る時だけオーケストレーターへ渡す仕事。  pyfltr: allow-comment"""
    new_work: bool = True
    """新しい作業を生む仕事。終了待ちの間は行わない。  pyfltr: allow-comment"""


JOBS: tuple[Job, ...] = (
    Job("dotfiles-update", Scope.PLACE, new_work=False),
    Job("alerts", Scope.REPOSITORY),
    Job("publication", Scope.REPOSITORY, new_work=False),
    Job("queue", Scope.PLACE),
    Job("report", Scope.PLACE, new_work=False),
    Job("operations", Scope.PLACE, 3 * 3600),
    Job("glatasks", Scope.PUBLISHING, 6 * 3600),
    Job("followup", Scope.REPOSITORY, 24 * 3600),
    Job("efficiency", Scope.PUBLISHING_OR_PRESSED, 24 * 3600, command=False),
)
KEYS = tuple(job.key for job in JOBS)
EFFICIENCY_JOB = "efficiency"
PRESSED_EFFICIENCY_SECONDS = 6 * 3600.0
"""Claudeの週次枠が新規の起動を止めているか、リセット前に尽きる見込みの間の、効率の点検の間隔。  pyfltr: allow-comment

2026年12月16日は、17:12の点検の後に枠が尽きる見込みになったが、次の期日は翌日の17:12で、ユーザーに指摘されるまで消費の偏りに気付けなかった。
"""
INTAKE_JOBS = frozenset({"queue", EFFICIENCY_JOB})
"""オーケストレーターへ渡す時に、未仕分けの改善点の件数を添える仕事。  pyfltr: allow-comment"""


def is_new_work(key: str) -> bool:
    return any(job.new_work for job in JOBS if job.key == key)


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
    pressed: Callable[[], bool] = lambda: False,
    publishing: Callable[[], bool],
    draining: bool = False,
) -> list[Due]:
    """期日を過ぎた定期の仕事と、単独でも起こす時刻。

    スーパーバイザーの実行・配送と`snapshot`の監査の読み取りが同じ定義で判定するための計算。
    期日は記録された前回の実施（`done`）から数え、一度も記録も配送もしていない仕事は
    最初のオーケストレーターの起動（`origin`、未定なら`now`）から数える。
    配送の成否を照会中の伝言（`in_flight`）が同じ前回の実施で運ぶ仕事は除く。
    記録がないまま届け済み（`sent`）の仕事は、期日を過ぎたまま未実施なので他の契機の伝言には毎回含めるが、
    単独では配送から間隔ごとに1回だけ起こし直す（オーケストレーターが記録しないまま起こし続けないため）。
    単独で起こすのは、期日から`DELIVERY_DEADLINE_SECONDS`の間に他の契機の伝言がなかった時だけにする。
    `pressed`が真の間は、効率の点検の間隔を`PRESSED_EFFICIENCY_SECONDS`にする（結果で期日が変わりうる時だけ呼ぶ）。
    `publishing`は公開担当の場所か（`publication_scope.publishing_place`）を返し、偽なら`Scope.PUBLISHING`の仕事を期日にせず、
    `Scope.PUBLISHING_OR_PRESSED`の仕事は`pressed`が真の間だけ`PRESSED_EFFICIENCY_SECONDS`の間隔で期日にする（要る時だけ呼ぶ）。
    `draining`（終了待ち）が真の間は、新しい作業を生む仕事を期日にしない。
    pyfltr: allow-comment
    """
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
    """スーパーバイザーが、コマンドで進めた仕事の実施を、動かし始めた時刻で記録する。

    同じ時に始めた仕事の次の期日がそろい、結果を1回の起こしで渡せるようにする。  pyfltr: allow-comment
    """
    _write(directory, {key: {"at": at}})


def _write(directory: pathlib.Path, entries: Mapping[str, Mapping[str, Any]]) -> None:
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
            current.update(entries)
            atomic_write(directory / FILE, json.dumps(current, ensure_ascii=False))
        finally:
            file_lock.release_lock(handle)

"""同時数を役割や担当ごとに分けて定めると合計を止める主体がなく、CPUが飽和して全操作の応答が遅れた（2026年11月15日の巡回
で作業中のCodexセッションが39まで増え、hookの所要が6倍を超えた）。
`atk agents wait`で子を待っている最中の委譲元（待機runの記録が実行中）と、子の起動の許可を待っている委譲元は、子を待
つだけとして数えない。
待つだけの親が枠を持つと子や孫を起動できずに全体が止まるためである。
担当の終了を取り込み統合を許して枠を空ける制御役が、担当で埋まった枠の空きを待つと、起こしが届かず全体が止まる（2026
年12月7日に約80分）。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import math
import os
import pathlib
import sys
import time
import uuid
from collections.abc import Callable, Generator

import psutil

from agent_toolkit._agents_server import manager_types, shared_layout
from agent_toolkit._atk import config_settings, status_resources
from agent_toolkit._common import agents_db, atomic_file, delivery_class, file_lock, status_reader, storage_locations
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import ActionableError

CONFIG_KEY = "agents_concurrency"
POLL_SECONDS = 1.0

ADMITTED_GRACE_SECONDS = 60.0
WAITING_STALE_SECONDS = 30.0
LOAD_FACTOR = 1.5
LOAD_RAMP_SECONDS = 60.0
"""1分の負荷平均には、始めた担当の分がこの程度遅れて表れる。
足さないと、負荷が下がった時に待っていた起動が一度に通り、また負荷が跳ね上がる。 pyfltr: allow-comment(判断の理由)
"""
LOAD_INTERVAL_SECONDS = 180.0
START_WAIT_SECONDS = 230.0
_RECENT_STARTS = "recent-starts"
_WORKING_STATUSES = frozenset({"starting", "running"})
EXEMPT_MODEL_TYPE = "orchestrate"


def exempt(model_type: object) -> bool:
    return model_type == EXEMPT_MODEL_TYPE


CALLER_GONE: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar("admission_caller_gone", default=None)

REPLY_AWAITED: contextvars.ContextVar[bool] = contextvars.ContextVar("admission_reply_awaited", default=True)


DEADLINE: contextvars.ContextVar[asyncio.Timeout | None] = contextvars.ContextVar("admission_deadline", default=None)


AGENT: contextvars.ContextVar[str | None] = contextvars.ContextVar("admission_agent", default=None)


_GONE = "依頼元が起動の許可を待つ間に応答を待たなくなったため、担当を起動していない"


class CallerGone(Exception):
    pass


class AdmissionTimeout(ActionableError):
    def __init__(self, waited: float, reason: str) -> None:
        super().__init__(
            f"起動の許可を{waited:.0f}秒待っても空きが出なかったため、担当を起動していない: {reason}",
            next_action=(
                "担当は作られていないので、同じ依頼をもう一度出せる。"
                "`start`で出し直すと列の最後に並ぶので、`start_submit`（CLIは`atk agents start-submit`）で頼み、"
                "空くまで順番を保って待つ"
            ),
        )
        delivery_class.mark(self, delivery_class.RESENDABLE)


def _waiting_on_children(root_session_id: str, owner_status_file: str, state_root: pathlib.Path | None) -> bool:
    """コマンド文字列や表示用の要約ではなく実際の待機の排他を使い、検索語・引用・要約の省略による誤判定を避ける。
    pyfltr: allow-comment(判断の理由)
    """
    lock_path = shared_layout.status_directory(root_session_id, state_root) / "wait-locks" / f"{owner_status_file}.lock"
    if not lock_path.exists():
        return False
    try:
        with lock_path.open("a+b") as handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return True
            file_lock.release_lock(handle)
    except OSError:
        return False
    return False


@dataclasses.dataclass(frozen=True)
class Limit:
    value: int | None
    source: str


def resolve_limit(setting: str, cpu_count: int | None = None) -> Limit:
    parsed = config_settings.parse_agents_concurrency(setting)
    if parsed is None:
        return Limit(None, f"{CONFIG_KEY}=off")
    kind, number = parsed
    if kind == "absolute":
        return Limit(int(number), f"{CONFIG_KEY}={setting}")
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return Limit(max(1, math.floor(cpus * number)), f"{CONFIG_KEY}={setting}（論理CPU {cpus}）")


def configured_limit() -> Limit:
    """`atk config`の設定（環境変数を含む）から上限を求める。

    旧設定の移行を伴う`config.resolve_mutable_setting`は使わず、保存値を読むだけにする。
    起動のたびに設定ファイルの書換えを起こさず、イベントループ上で書込を行わないためである。
    pyfltr: allow-comment(判断の理由)
    """
    return resolve_limit(config_settings.raw_mutable_setting(CONFIG_KEY))


def admission_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = _state_paths.state_dir() if state_root is None else state_root
    return root / "agents-server" / "admission"


def gates_load() -> bool:
    """負荷で起動を待たせるホストか。測って決めたLinuxだけで働かせる。 pyfltr: allow-comment(判断の理由)"""
    return sys.platform.startswith("linux")


def host_load() -> tuple[float, int] | None:
    if not gates_load() or any(os.environ.get(name) for name in storage_locations.TEST_ENVS):
        return None
    return status_resources.load_pressure()


def _recent_starts(directory: pathlib.Path, now: float) -> list[float]:
    try:
        values = json.loads((directory / _RECENT_STARTS).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, (int, float)) and 0 <= now - value < LOAD_INTERVAL_SECONDS]


def _load_block(observation: Observation, starts: list[float], waited: float, now: float) -> str | None:
    if (load := host_load()) is None:
        return None
    average, cores = load
    ramping = sum(now - started < LOAD_RAMP_SECONDS for started in starts)
    if average + ramping < LOAD_FACTOR * cores:
        return None
    if observation.working + observation.admitted == 0:
        return None
    if not starts and waited >= LOAD_INTERVAL_SECONDS:
        return None
    return f"ホストの負荷が高い（1分の負荷平均{average:.1f}、直近1分の起動{ramping}件、論理CPU {cores}の{LOAD_FACTOR}倍以上）"


@dataclasses.dataclass(frozen=True)
class Observation:
    working: int
    admitted: int
    waiting: int
    failures: tuple[str, ...] = ()
    working_sessions: tuple[str, ...] = ()


def _live(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        return psutil.pid_exists(pid)
    except psutil.Error, OSError:
        return True


def _read_tickets(directory: pathlib.Path, now: float) -> list[tuple[pathlib.Path, dict[str, object]]]:
    tickets: list[tuple[pathlib.Path, dict[str, object]]] = []
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return tickets
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except OSError, UnicodeError, ValueError:
            payload = None
        admitted_at = payload.get("admitted_at") if isinstance(payload, dict) else None
        refreshed_at = payload.get("requested_at") if isinstance(payload, dict) else None
        expired = (isinstance(admitted_at, (int, float)) and now - admitted_at > ADMITTED_GRACE_SECONDS) or (
            admitted_at is None and isinstance(refreshed_at, (int, float)) and now - refreshed_at > WAITING_STALE_SECONDS
        )
        if not isinstance(payload, dict) or not _live(payload.get("pid")) or expired:
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        tickets.append((path, payload))
    return tickets


def observe(state_root: pathlib.Path | None = None, *, now: float | None = None) -> Observation:
    now = time.time() if now is None else now
    tickets = _read_tickets(admission_directory(state_root), now)
    waiting_hosts = {
        str(payload["host_session_id"])
        for _path, payload in tickets
        if payload.get("admitted_at") is None and isinstance(payload.get("host_session_id"), str)
    }
    waiting_agents = {payload.get("agent_id") for _path, payload in tickets}
    sessions: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    waiting_parents: set[str] = set()
    cutoff = status_reader.heartbeat_cutoff()
    for root_session_id in shared_layout.list_root_session_ids(state_root):
        snapshot = status_reader.load_root(root_session_id, state_root, cutoff=cutoff, agents=())
        sessions.update(snapshot.sessions)
        failures.extend(snapshot.failures)
        owners = {
            (str(value["owner_status_file"]), str(value["host_session_id"]))
            for value in snapshot.sessions.values()
            if isinstance(value.get("owner_status_file"), str) and isinstance(value.get("host_session_id"), str)
        }
        owners |= agents_db.owners(root_session_id, state_root)
        waiting_parents.update(host for owner, host in owners if _waiting_on_children(root_session_id, owner, state_root))
    sessions = {key: value for key, value in sessions.items() if not agents_db.is_agent_id(key)}
    sessions.update((row["session_id"], row) for row in agents_db.rows(state_root=state_root, states=("active",)))
    active = {
        key: value
        for key, value in sessions.items()
        if value.get("status") in _WORKING_STATUSES and not exempt(value.get("model_type")) and key not in waiting_agents
    }
    only_waiting = waiting_hosts | waiting_parents
    working_sessions = tuple(
        sorted(
            key for key, value in active.items() if key not in only_waiting and value.get("conversation_id") not in only_waiting
        )
    )

    admitted = sum(1 for _path, payload in tickets if payload.get("admitted_at") is not None)
    waiting = sum(1 for _path, payload in tickets if payload.get("admitted_at") is None)
    return Observation(len(working_sessions), admitted, waiting, tuple(failures), working_sessions)


@dataclasses.dataclass
class Admission:
    path: pathlib.Path | None
    waited_seconds: float
    limit: Limit
    reason: str | None = None

    def release(self) -> None:
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.unlink()

    def response_fields(self) -> manager_types.Empty | manager_types.AdmissionWait:
        if self.waited_seconds < POLL_SECONDS:
            return {}
        return {"admission_wait_seconds": round(self.waited_seconds, 1), "admission_limit": self.reason or self.limit.source}


@contextlib.contextmanager
def _locked(directory: pathlib.Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


def _atomic_write(path: pathlib.Path, payload: manager_types.WaitingTicket | manager_types.AdmittedTicket) -> None:
    atomic_file.atomic_write(path, json.dumps(payload, ensure_ascii=False))


def _is_next(ticket: pathlib.Path, tickets: list[tuple[pathlib.Path, dict[str, object]]], *, new: bool) -> bool:
    ahead = [payload for path, payload in tickets if path < ticket and payload.get("admitted_at") is None]
    if not ahead:
        return True
    return not new and bool(ahead[0].get("load_wait")) and all(payload.get("new") for payload in ahead)


async def acquire(
    host_session_id: str | None,
    *,
    limit: Limit | None = None,
    state_root: pathlib.Path | None = None,
    sleep: Callable[[float], object] | None = None,
    model_type: str | None = None,
    new: bool = False,
    wait_limit: float | None = None,
) -> Admission:
    """待ち始めた時の値を使い続けると、上限を上げた後も先頭の待ちが古い上限のまま残り、後ろの起動を全部止める（2026年12
    月23日に約6分）。 pyfltr: allow-comment(判断の理由)
    """
    fixed = limit
    limit = await asyncio.to_thread(configured_limit) if fixed is None else fixed
    gone = CALLER_GONE.get()
    if gone is not None and gone.is_set():
        raise CallerGone(_GONE)
    if limit.value is None or exempt(model_type):
        return Admission(None, 0.0, limit)
    reason: str | None = None
    load_wait = False
    directory = admission_directory(state_root)
    started = time.monotonic()
    ticket = directory / f"{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex}.json"
    agent_id = AGENT.get()
    with _locked(directory):
        _atomic_write(
            ticket,
            {
                "pid": os.getpid(),
                "host_session_id": host_session_id,
                "agent_id": agent_id,
                "requested_at": time.time(),
                "new": new,
            },
        )
    deadline = DEADLINE.get()
    ends = None if deadline is None else deadline.when()
    try:
        while True:
            if gone is not None and gone.is_set():
                raise CallerGone(_GONE)
            if deadline is not None and ends is not None:
                deadline.reschedule(ends + time.monotonic() - started)
            with _locked(directory):
                now, waited = time.time(), time.monotonic() - started
                if _is_next(ticket, _read_tickets(directory, now), new=new):
                    if fixed is None:
                        limit = configured_limit()
                    observation = observe(state_root, now=now)
                    starts = _recent_starts(directory, now)
                    block, load_wait = None, False
                    if limit.value is not None:
                        if observation.working + observation.admitted >= limit.value:
                            block = limit.source
                        elif new:
                            block = _load_block(observation, starts, waited, now)
                            load_wait = block is not None
                    if block is None:
                        if new:
                            atomic_file.atomic_write(directory / _RECENT_STARTS, json.dumps([*starts, now]))
                        _atomic_write(
                            ticket,
                            {
                                "pid": os.getpid(),
                                "host_session_id": host_session_id,
                                "agent_id": agent_id,
                                "admitted_at": now,
                            },
                        )
                        return Admission(ticket, waited, limit, reason)
                    reason = block
                elif reason is None:
                    reason = f"先に頼まれた起動が待っている（{limit.source}）"
                if wait_limit is not None and waited >= wait_limit:
                    raise AdmissionTimeout(waited, reason or limit.source)
                _atomic_write(
                    ticket,
                    {
                        "pid": os.getpid(),
                        "host_session_id": host_session_id,
                        "agent_id": agent_id,
                        "requested_at": now,
                        "new": new,
                        "load_wait": load_wait,
                    },
                )
            result = (sleep or asyncio.sleep)(POLL_SECONDS)
            if asyncio.iscoroutine(result):
                await result
    except BaseException:
        with contextlib.suppress(OSError):
            ticket.unlink()
        raise

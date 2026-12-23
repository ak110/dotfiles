"""マシン全体で作業中の委譲先の数を数え、上限に達した起動を空きが出るまで待たせる。  pyfltr: allow-comment

同時数を役割や担当ごとに分けて定めると合計を止める主体がなく、CPUが飽和して全操作の応答が遅れた
（2026年11月15日の巡回で作業中のCodexセッションが39まで増え、hookの所要が6倍を超えた）。
このため起動経路そのものでエンジン・役割・起動ディレクトリを問わず合算する。

作業中の数は既存の状態ファイル（30秒周期のheartbeat付き）から求め、新しい常駐の監視は作らない。
子を持つ委譲元も自身が作業を続けていれば作業中に数える。
`atk agents wait`で子を待っている最中の委譲元（待機runの記録が実行中）と、子の起動の許可を待っている委譲元は、
子を待つだけとして数えない。
空きを待って再開する会話も、許可の印を放すまで数えない。runnerの担当は再開の前から動作中と記録されるため、
数えると自分の空きを自分で塞ぎ、待つ追送が上限の数だけ重なると誰も始まらない。
待つだけの親が枠を持つと子や孫を起動できずに全体が止まるためである。
上限の判定は起動の許可時点で行う。許可を待つ間は依頼元を数えないため、許可後に依頼元が待機へ入らず作業を続けると、
依頼元1件につき最大1件だけ一時的に上限を超える（2026年11月17日のオーケストレーターの技術判断。起動を待たせたまま即時に返す方式は
識別子をバックエンドが起動時に払い出すため採らない）。
許可を待つ間に依頼元が応答を待たなくなった起動（`CALLER_GONE`）は、許可せずに待ちから外す。
依頼元が打ち切った後に担当が起動し、出し直した同じ依頼と2重に動くのを防ぐためである。  pyfltr: allow-comment

process-loopのオーケストレーター（`model_type`が`orchestrate`の会話）は数えず、待ちにも並べない。
担当の終了を取り込み統合を許して枠を空ける制御役が、担当で埋まった枠の空きを待つと、起こしが届かず全体が止まる
（2026年12月7日に約80分）。1つのprocess-loopに1つのため、上限を超えるのは最大でその数に限る。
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
import time
import uuid
from collections.abc import Callable, Generator

import psutil

from agent_toolkit._agents_server import manager_types, shared_layout
from agent_toolkit._atk import config_settings
from agent_toolkit._common import agents_db, atomic_file, file_lock, status_reader
from agent_toolkit._common import state_paths as _state_paths

CONFIG_KEY = "agents_concurrency"
DEFAULT_SETTING = "1.5x"
POLL_SECONDS = 1.0

ADMITTED_GRACE_SECONDS = 60.0
# 待機中の記録は毎回の照会で更新する。長く更新のない記録は、共有サービスのように生存し続けるプロセス内で
# 待機が失われたものとして削除し、依頼順の先頭を塞がないようにする。
WAITING_STALE_SECONDS = 30.0
_WORKING_STATUSES = frozenset({"starting", "running"})
EXEMPT_MODEL_TYPE = "orchestrate"


def exempt(model_type: object) -> bool:
    return model_type == EXEMPT_MODEL_TYPE


DELIVERY_LIMIT: contextvars.ContextVar[asyncio.Timeout | None] = contextvars.ContextVar("delivery_limit", default=None)
"""空きを待つ時間を数えない、配送の期限。送った側が応答を待たないrunnerの追送だけが設定する。  pyfltr: allow-comment"""
CALLER_GONE: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar("admission_caller_gone", default=None)
"""依頼元が応答を待たなくなった時に設定される事象。受付側が作り、許可を待つ起動だけが見る。  pyfltr: allow-comment"""


class CallerGone(Exception):
    """許可を待つ間に依頼元が応答を待たなくなったため、起動しなかった。  pyfltr: allow-comment"""


def _waiting_on_children(root_session_id: str, owner_status_file: str, state_root: pathlib.Path | None) -> bool:
    """書込主体の委譲元が`atk agents wait`で子を待っている最中かを、待機が保持する排他から返す。  pyfltr: allow-comment

    コマンド文字列や表示用の要約ではなく実際の待機の排他を使い、検索語・引用・要約の省略による誤判定を避ける。
    取得できた場合は待機が終わっているので直ちに解放する。取得は非ブロッキングで行い、待機中の側を待たせない。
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
    """論理CPU数に比例する上限を求める。CPU数を取得できない環境は1CPUとして扱う。"""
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
    """
    return resolve_limit(config_settings.raw_mutable_setting(CONFIG_KEY))


def admission_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = _state_paths.state_dir() if state_root is None else state_root
    return root / "agents-server" / "admission"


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
    # 再開する会話は、待つ間は枠を使わず、許可の後は許可の印が1つ分を数える。  # pyfltr: allow-comment
    resuming = {str(payload["session_id"]) for _path, payload in tickets if payload.get("session_id") is not None}
    sessions: dict[str, dict[str, object]] = {}
    failures: list[str] = []
    waiting_parents: set[str] = set()
    cutoff = status_reader.heartbeat_cutoff()
    for root_session_id in shared_layout.list_root_session_ids(state_root):
        snapshot = status_reader.load_root(root_session_id, state_root, cutoff=cutoff)
        sessions.update(snapshot.sessions)
        failures.extend(snapshot.failures)
        owners = {
            (str(value["owner_status_file"]), str(value["host_session_id"]))
            for value in snapshot.sessions.values()
            if isinstance(value.get("owner_status_file"), str) and isinstance(value.get("host_session_id"), str)
        }
        waiting_parents.update(host for owner, host in owners if _waiting_on_children(root_session_id, owner, state_root))
    # runnerの担当は、起動の許可を待つ間を数えず、始まったものだけを数える。  # pyfltr: allow-comment
    sessions = {key: value for key, value in sessions.items() if not agents_db.is_agent_id(key)}
    sessions.update((row["session_id"], row) for row in agents_db.rows(state_root=state_root, states=("active",)))
    active = {
        key: value
        for key, value in sessions.items()
        if value.get("status") in _WORKING_STATUSES and not exempt(value.get("model_type"))
    }
    only_waiting = waiting_hosts | waiting_parents | resuming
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

    def release(self) -> None:
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.unlink()

    def response_fields(self) -> manager_types.Empty | manager_types.AdmissionWait:
        if self.waited_seconds < POLL_SECONDS:
            return {}
        return {"admission_wait_seconds": round(self.waited_seconds, 1), "admission_limit": self.limit.source}


def _atomic_write(path: pathlib.Path, payload: manager_types.WaitingTicket | manager_types.AdmittedTicket) -> None:
    atomic_file.atomic_write(path, json.dumps(payload, ensure_ascii=False))


@contextlib.contextmanager
def _outside_delivery_limit() -> Generator[None]:
    """空きを待つ間は配送の期限を止め、待ち終えたら残りの時間から数え直す。  pyfltr: allow-comment"""
    limit = DELIVERY_LIMIT.get()
    if limit is None or (deadline := limit.when()) is None:
        yield
        return
    loop = asyncio.get_running_loop()
    remaining = deadline - loop.time()
    limit.reschedule(None)
    try:
        yield
    finally:
        # 送る側が取り消された後は、期限を持つ処理がもうない。  # pyfltr: allow-comment
        with contextlib.suppress(RuntimeError):
            limit.reschedule(loop.time() + remaining)


@contextlib.contextmanager
def _locked(directory: pathlib.Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


async def acquire(
    host_session_id: str | None,
    *,
    limit: Limit | None = None,
    state_root: pathlib.Path | None = None,
    sleep: Callable[[float], object] | None = None,
    model_type: str | None = None,
    session_id: str | None = None,
) -> Admission:
    """`session_id`は、空きを得て再開する会話。新しい担当の起動では渡さない。  pyfltr: allow-comment"""
    with _outside_delivery_limit():
        return await _acquire(host_session_id, limit, state_root, sleep, model_type, session_id)


async def _acquire(
    host_session_id: str | None,
    limit: Limit | None,
    state_root: pathlib.Path | None,
    sleep: Callable[[float], object] | None,
    model_type: str | None,
    session_id: str | None,
) -> Admission:
    limit = await asyncio.to_thread(configured_limit) if limit is None else limit
    if limit.value is None or exempt(model_type):
        return Admission(None, 0.0, limit)
    directory = admission_directory(state_root)
    owner: manager_types.TicketOwner = {"pid": os.getpid(), "host_session_id": host_session_id, "session_id": session_id}
    started = time.monotonic()
    ticket = directory / f"{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex}.json"
    with _locked(directory):
        _atomic_write(ticket, {**owner, "requested_at": time.time()})
    gone = CALLER_GONE.get()
    try:
        while True:
            if gone is not None and gone.is_set():
                raise CallerGone("依頼元が起動の許可を待つ間に応答を待たなくなったため、担当を起動していない")
            with _locked(directory):
                now = time.time()
                waiting = sorted(path for path, payload in _read_tickets(directory, now) if payload.get("admitted_at") is None)
                # 許可されうるのは依頼順の先頭だけなので、全rootの状態ファイルは先頭の待機だけが読む。
                # 待機の全員が毎秒読むと、待つ起動の数だけ全rootの走査が重なる。
                if waiting and waiting[0] == ticket:
                    observation = observe(state_root, now=now)
                    if observation.working + observation.admitted < limit.value:
                        _atomic_write(ticket, {**owner, "admitted_at": now})
                        return Admission(ticket, time.monotonic() - started, limit)
                # 待機の継続を示す時刻を更新する。外から消された場合も依頼順を保てるよう、元の名前で書き直す。
                _atomic_write(ticket, {**owner, "requested_at": now})
            result = (sleep or asyncio.sleep)(POLL_SECONDS)
            if asyncio.iscoroutine(result):
                await result
    except BaseException:
        with contextlib.suppress(OSError):
            ticket.unlink()
        raise

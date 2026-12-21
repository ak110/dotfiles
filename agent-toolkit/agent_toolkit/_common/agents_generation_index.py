from __future__ import annotations

import contextlib
import copy
import json
import os
import pathlib
import re
import sys
from collections import OrderedDict
from collections.abc import Generator
from threading import Lock
from time import time_ns
from typing import Any, Literal, NamedTuple, TypedDict

lazy import psutil

from agent_toolkit._common import file_lock, private_directory, service_alive
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._common import process_identity

REPOSITORY_READER_MINIMUM = (2, 311, 0)
_WINDOWS_EPOCH = 116444736000000000
_SECOND_NS = 1_000_000_000
_INDEX_CACHE_LIMIT = 8
type _IndexStamp = tuple[int, int, int, int, int]
_index_cache: OrderedDict[pathlib.Path, tuple[int, _IndexStamp, dict[str, Any] | None]] = OrderedDict()
_index_cache_lock = Lock()


def version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def reads_separated_repositories(version: str) -> bool:
    return version_tuple(version) >= REPOSITORY_READER_MINIMUM


_REOPEN_LIMIT = 20


@contextlib.contextmanager
def _index_lock(directory: pathlib.Path) -> Generator[pathlib.Path]:
    # 索引の記録を読む側が、名前空間の違う管理サービスの生存を印で判定できるようにする。  # pyfltr: allow-comment
    service_alive.register(directory)
    lock = directory / "generations.lock"
    for _attempt in range(_REOPEN_LIMIT):
        directory.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
        try:
            handle = lock.open("a+", encoding="utf-8")
        except FileNotFoundError:
            # pyfltr: allow-comment 使い終わった隔離領域の削除（service_prune）と重なった時は、作り直した領域で取り直す。
            continue
        with handle:
            file_lock.acquire_lock(handle)
            try:
                if file_lock.still_at(handle, lock):
                    yield directory / "generations.json"
                    return
            finally:
                file_lock.release_lock(handle)
    raise OSError(f"世代索引のロックを取るたびに管理領域が置き換わりました: {directory}")


class _InitialIndex(TypedDict):
    schema: Literal[1]
    next_epoch: int
    current: None
    generations: dict[str, object]


def _read_index(path: pathlib.Path, *, allow_missing: bool = True) -> dict[str, Any]:
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        if not allow_missing:
            raise
        data = dict(_InitialIndex(schema=1, next_epoch=1, current=None, generations={}))
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("generations"), dict):
        raise ValueError(f"管理サービスの世代索引が不正: {path}")
    return data


@contextlib.contextmanager
def locked_index(directory: pathlib.Path, *, write: bool = True) -> Generator[dict[str, Any]]:
    with _index_lock(directory) as path:
        data = _read_index(path)
        yield data
        if write:
            save_locked_index(directory, data)


@contextlib.contextmanager
def repository_reader_boundary(directory: pathlib.Path) -> Generator[dict[str, Any]]:
    directory.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
    with (directory / "startup.lock").open("a+", encoding="utf-8") as startup:
        file_lock.acquire_lock(startup)
        try:
            with locked_index(directory, write=False) as data:
                yield data
        finally:
            file_lock.release_lock(startup)


def save_locked_index(directory: pathlib.Path, data: dict[str, Any]) -> None:
    atomic_write(directory / "generations.json", json.dumps(data, ensure_ascii=False))


def _current_entry(path: pathlib.Path) -> dict[str, Any] | None:
    data = _read_index(path)
    entry = data["generations"].get(data["current"])
    return dict(entry) if entry is not None else None


def _file_stamp(path: pathlib.Path) -> _IndexStamp | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return _stat_stamp(info) if info.st_ino else None


def _stat_stamp(info: os.stat_result) -> _IndexStamp:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _cached_current(path: pathlib.Path, stamp: _IndexStamp) -> dict[str, Any] | None:
    with _index_cache_lock:
        cached = _index_cache.get(path)
        if cached is not None and cached[1] == stamp:
            _index_cache.move_to_end(path)
            return copy.deepcopy(cached[2])
        if cached is not None:
            os.close(_index_cache.pop(path)[0])

    # 時計が戻っても、保持中のinodeは別の索引に再利用されない。  # pyfltr: allow-comment
    try:
        fd = os.open(path, os.O_PATH)
    except OSError:
        return _current_entry(path)
    keep = False
    try:
        if _stat_stamp(os.fstat(fd)) == stamp:
            entry = _current_entry(path)
            if _file_stamp(path) == stamp:
                with _index_cache_lock:
                    previous = _index_cache.pop(path, None)
                    if previous is not None:
                        os.close(previous[0])
                    if len(_index_cache) == _INDEX_CACHE_LIMIT:
                        os.close(_index_cache.popitem(last=False)[1][0])
                    _index_cache[path] = fd, stamp, entry
                    keep = True
                return copy.deepcopy(entry)
        return _current_entry(path)
    finally:
        if not keep:
            os.close(fd)


def current_generation(directory: pathlib.Path) -> dict[str, Any] | None:
    with _index_lock(directory) as path:
        # 原子的置換を行うLinuxの読み取りだけを再利用し、変更を決める側は毎回本文を読む。  # pyfltr: allow-comment
        if sys.platform == "linux" and (stamp := _file_stamp(path)) is not None:
            mtime, ctime = stamp[-2:]
            # 秒精度のファイルシステムでは、同じ秒の置換や更新を見落とさないよう直近の本文は毎回読む。  # pyfltr: allow-comment
            coarse = mtime % _SECOND_NS == 0 or ctime % _SECOND_NS == 0
            if not coarse or max(mtime, ctime) // _SECOND_NS < time_ns() // _SECOND_NS:
                return _cached_current(path, stamp)
        return _current_entry(path)


class UnknownGeneration(NamedTuple):
    name: str
    version: str
    reason: str


class NonAcceptingObservation(NamedTuple):
    live: int
    unknown: list[UnknownGeneration]


def observe_non_accepting(directory: pathlib.Path) -> NonAcceptingObservation | None:
    """共有領域の索引から、受付中でない生存確認済みの登録数と判定不能の登録を返す。  pyfltr: allow-comment

    原子的に保存された索引の1版だけを読み、受付や資源の状態は変更しない。
    索引のない領域や判定不能の登録を、確認済みの0件と区別する。
    公開前の予約（`ready`が偽で`process`欄の無い項目）は、起動した世代が書く受付記録のプロセスで判定する。
    受付記録のファイルが無い予約は、まだプロセスを起動していないため数えない。
    公開済みなのに`process`欄の無い項目、辞書でない項目、`process`が空の受付記録は壊れた記録として判定不能に数える。
    予約の記録は、同じ版の旧内容が新しい順序で予約し直すのを防ぐため索引から消さない。
    """
    try:
        data = _read_index(directory / "generations.json", allow_missing=False)
        current = data["current"]
        generations = data["generations"]
        if current is not None and (not isinstance(current, str) or current not in generations):
            return None
    except OSError, ValueError, KeyError, TypeError:
        return None
    live = 0
    unknown: list[UnknownGeneration] = []
    for name, entry in generations.items():
        if name == current:
            continue
        if not isinstance(entry, dict):
            unknown.append(_unknown(name, entry, "索引の項目が不正"))
            continue
        if "process" in entry:
            process = entry["process"]
        elif entry.get("ready") is not False:
            unknown.append(_unknown(name, entry, "予約でない項目にprocess欄が無い"))
            continue
        else:
            try:
                process = _receipt_process(directory, name)
            except (OSError, ValueError) as error:
                unknown.append(_unknown(name, entry, f"受付記録を読めない（{type(error).__name__}）"))
                continue
            if process is _NO_RECEIPT:
                continue
        visible, reason = _observe_generation_process(directory, process)
        live += visible is True
        if visible is None:
            unknown.append(_unknown(name, entry, reason))
    return NonAcceptingObservation(live, unknown)


def _unknown(name: str, entry: object, reason: str) -> UnknownGeneration:
    version = entry.get("version") if isinstance(entry, dict) else None
    return UnknownGeneration(name, version if isinstance(version, str) else "不明", reason)


_NO_RECEIPT = object()


def _receipt_process(directory: pathlib.Path, name: str) -> object:
    try:
        receipt = json.loads((directory / f"{name}.json").read_bytes())
    except FileNotFoundError:
        return _NO_RECEIPT
    if not isinstance(receipt, dict) or "process" not in receipt:
        raise ValueError(f"受付記録が不正: {name}")
    return receipt.get("process")


def observe_generation_process(directory: pathlib.Path, process: object) -> bool | None:
    return _observe_generation_process(directory, process)[0]


def _observe_generation_process(directory: pathlib.Path, process: object) -> tuple[bool | None, str]:
    if not isinstance(process, str) or not re.fullmatch(r"[1-9][0-9]{0,9}:[0-9]{1,20}", process):
        return None, f"process欄が形式不一致（{process!r:.40}）"
    try:
        visible = _generation_process_liveness(process, unknown_start=None)
        if visible is not True and service_alive.held_in_namespace(directory, process):
            return True, ""
    except (OSError, OverflowError) as error:
        return None, f"生存確認で例外（{type(error).__name__}）"
    return visible, "" if visible is not None else f"プロセスの権限拒否か開始時刻の不明（{process}）"


def generation_process_alive(value: object) -> bool:
    return generation_process_liveness(value) is not False or service_alive.held(value)


def registered_live_writer(state_root: pathlib.Path, pid: int) -> bool:
    for directory in service_alive.service_directories(state_root):
        try:
            entries = _read_index(directory / "generations.json")["generations"]
        except OSError, ValueError:
            continue
        for entry in entries.values():
            process = entry.get("process")
            if isinstance(process, str) and process.startswith(f"{pid}:") and generation_process_liveness(process) is True:
                return True
    return False


def generation_process_liveness(value: object) -> bool | None:
    return _generation_process_liveness(value, unknown_start=False)


def _generation_process_liveness(value: object, *, unknown_start: bool | None) -> bool | None:
    if not isinstance(value, str):
        return False
    try:
        pid, started = map(int, value.split(":"))
        process = psutil.Process(pid)
        if process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
            return False
        if os.name == "nt":
            # FILETIMEとpsutilのfloat秒で丸めが異なる。書込許可でなく生存側に倒す判定に限る。pyfltr: allow-comment
            return abs(process.create_time() - (started - _WINDOWS_EPOCH) / 10_000_000) <= 0.00001
        try:
            actual = process_identity.start_id(process)
            ticks = int(actual.rsplit(":", 1)[-1]) if actual is not None else None
        except ValueError:
            return unknown_start
        if ticks is None:
            return unknown_start
        return ticks == started
    except ValueError, psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return None

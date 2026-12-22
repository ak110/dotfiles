"""turn番号と終了時刻で区別した未回収結果の公開・読取・排他回収。"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import pathlib
import stat
import threading
import time
from collections.abc import Generator, Iterator, Mapping
from typing import Any, NotRequired, TypedDict, cast

from agent_toolkit._agents_server import load_breakdown, result_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.result_projection import (
    append_result_next_action,
    public_result,
    with_result_next_action,
)
from agent_toolkit._agents_server.shared_layout import (
    published_markers_directory,
    result_session_id,
    results_directory,
    valid_session_id,
)
from agent_toolkit._agents_server.turn_state import TERMINAL_STATUSES
from agent_toolkit._agents_server.wait_targets import release_wait_target
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, acquire_until, release_lock
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.session_layout import AUTO_RESUME_COLLECTOR

type ResultEnd = tuple[int, str]


class RetainedResult(TypedDict):
    status: status_reader.EndStatus
    session: NotRequired[object]
    owner_status_file: NotRequired[object]
    turn_seq: NotRequired[Any]
    finalized_at: NotRequired[Any]
    agent_message: NotRequired[Any]
    error: NotRequired[object]


class ReadResult(TypedDict):
    status: status_reader.EndStatus
    agent_message: str
    turn_seq: int
    finalized_at: str
    owner_status_file: NotRequired[object]
    error: NotRequired[object]


def result_end(payload: Mapping[str, object]) -> ResultEnd | None:
    seq, finalized = payload.get("turn_seq"), payload.get("finalized_at")
    return (seq, finalized) if isinstance(seq, int) and not isinstance(seq, bool) and isinstance(finalized, str) else None


def _suffix(end: ResultEnd) -> str:
    return f"{end[0]}-{hashlib.sha256(end[1].encode()).hexdigest()}"


def _published(path: pathlib.Path, end: ResultEnd) -> pathlib.Path:
    return published_markers_directory(path.parent, path.stem) / _suffix(end)


class Busy(OSError):
    """待機の期限までに結果のロックを取れなかった。原本は待ち行列に残る。  pyfltr: allow-comment"""


@contextlib.contextmanager
def _locked(path: pathlib.Path, *, blocking: bool = True, deadline: float | None = None) -> Generator[None]:
    """`deadline`（`time.monotonic`の時刻）を渡すと、その時刻までに取れなければ`Busy`を送出する。  pyfltr: allow-comment"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        try:
            if deadline is None:
                acquire_lock(stream, blocking=blocking)
            else:
                acquire_until(stream, deadline, target=str(path))
        except OSError as error:
            # 期限付きの打ち切りはOSのエラー番号（WindowsのEACCES）によらず`Busy`にする。  # pyfltr: allow-comment
            if deadline is not None:
                raise Busy(str(error)) from error
            if blocking or not isinstance(error, PermissionError):
                raise
            # Windowsの非ブロック取得は他の所有者がいる場合にEACCESを返す。
            raise BlockingIOError(str(error)) from error
        try:
            yield
        finally:
            release_lock(stream)


class _UnreadableResult(ValueError):
    pass


def _read(path: pathlib.Path, *, allow_missing_status: bool = False) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError) as error:
        raise _UnreadableResult(f"{path}: {error}") from error
    if not isinstance(value, dict):
        raise _UnreadableResult(f"{path}: 最上位が辞書ではありません")
    if not isinstance(value.get("status"), str) and not (allow_missing_status and "status" not in value):
        raise _UnreadableResult(f"{path}: statusが文字列ではありません")
    return value


@functools.lru_cache(maxsize=128)
def _warn_unreadable(message: str) -> None:
    _LOG.warning("終了結果を読めないため原本を保持した: %s。権限と内容を確認してから再回収する", message)


def _entries(
    path: pathlib.Path,
    *,
    expected_turn_seq: int | None = None,
    end: ResultEnd | None = None,
    unreadable: list[str] | None = None,
) -> Iterator[tuple[pathlib.Path, dict[str, Any]]]:
    others = path.parent.glob(f"{path.stem}.*.json") if end is None else [path.with_suffix(f".{_suffix(end)}.json")]

    for candidate in (*others, path):
        try:
            payload = _read(candidate)
        except _UnreadableResult as error:
            message = str(error)
            if unreadable is not None:
                unreadable.append(message)
            else:
                _warn_unreadable(message)
            continue
        if payload is None or (expected_turn_seq is not None and payload.get("turn_seq") != expected_turn_seq):
            continue
        if end is None or result_end(payload) == end:
            yield candidate, payload


def mark_published(path: pathlib.Path, end: ResultEnd) -> None:
    marker = _published(path, end)
    if not marker.exists():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()


@load_breakdown.measure("legacy_slots")
def expose_legacy_slots(directory: pathlib.Path, owner: str, *, sessions: set[str] | None = None) -> bool:
    """旧名の結果を正規の名前へ補う。回収中で見送った会話があればTrueを返す。  pyfltr: allow-comment"""
    deferred = False
    if not directory.is_dir():
        return deferred
    for identifier in {result_session_id(entry) for entry in directory.glob("*.*.json")}:
        if identifier is None or (sessions is not None and identifier not in sessions):
            continue
        path = directory / f"{identifier}.json"
        if path.exists():
            continue
        with contextlib.ExitStack() as locks:
            try:
                locks.enter_context(_locked(directory / f".{identifier}.claim.lock", blocking=False))
            except BlockingIOError, PermissionError:
                # 回収中のCLIを待たず、次の保存で旧名を補う。
                deferred = True
                continue
            with _locked(path.with_suffix(".publish.lock")):
                if not path.exists():
                    owned = (item for item in _entries(path) if _owned(item[1], owner))
                    oldest = min(owned, key=lambda item: result_end(item[1]) or (-1, ""), default=None)
                    if oldest is not None:
                        oldest[0].rename(path)
    return deferred


# 更新時刻は数msの粒度のため、直前に変わったディレクトリは同じ時刻の後続の変更を見分けられない。  pyfltr: allow-comment
STAMP_SETTLE_NS = 1_000_000_000


class LegacyScan:
    """結果のディレクトリごとに、旧名を補う全件の列挙を一覧が変わった時だけにする。

    前回の走査から一覧（更新時刻）と対象の会話が変わらず、回収中で見送った会話もなければ列挙を省く。
    直前に変わったディレクトリと、見送りがある時は`interval`ごとに走査し直す。  pyfltr: allow-comment
    """

    def __init__(self) -> None:
        self._stamp: tuple[int, int, int] | None = None
        self._sessions: frozenset[str] | None = None
        self._settled = False
        self._next = 0.0

    def expose(self, directory: pathlib.Path, owner: str, *, sessions: set[str] | None, interval: float) -> None:
        try:
            info = directory.stat()
        except OSError:
            self._stamp = None
            return
        stamp = info.st_ino, info.st_mtime_ns, info.st_ctime_ns
        now = time.monotonic()
        requested = None if sessions is None else frozenset(sessions)
        covered = self._sessions is None or (requested is not None and requested <= self._sessions)
        if stamp == self._stamp and covered and (self._settled or now < self._next):
            return
        # pyfltr: allow-comment 走査の時点で直前に変わった一覧は、同じ時刻の後続の変更を見分けられない。
        # pyfltr: allow-comment そのため次の間隔で再び走査する。
        fresh = time.time_ns() - info.st_mtime_ns <= STAMP_SETTLE_NS
        deferred = expose_legacy_slots(directory, owner, sessions=sessions)
        self._settled = not deferred and not fresh
        # 走査前の値を残し、走査中の変更と自分の改名は次の呼出しで走査し直す。  pyfltr: allow-comment
        self._stamp, self._sessions, self._next = stamp, requested, now + interval


def legacy_publication(path: pathlib.Path, *, missing: ResultEnd | None = None) -> ResultEnd | None:
    try:
        payload = _read(path, allow_missing_status=True)
    except _UnreadableResult as error:
        _warn_unreadable(str(error))
        return None
    return result_end(payload) if payload is not None else missing


_RESULT_END_CACHE_LIMIT = 256
_RESULT_END_CACHE_LOCK = threading.Lock()
_RESULT_END_CACHE: dict[pathlib.Path, tuple[tuple[int, int, int], ResultEnd | None, str | None]] = {}


def _cached_result_end(candidate: pathlib.Path) -> tuple[bool, ResultEnd | None, str | None]:
    """結果ファイルの`stat()`が不変ならJSON読み直しを省き、`(実在, ResultEnd, 読取失敗理由)`を返す。  pyfltr: allow-comment"""
    try:
        info = candidate.stat()
    except FileNotFoundError:
        with _RESULT_END_CACHE_LOCK:
            _RESULT_END_CACHE.pop(candidate, None)
        return False, None, None
    except OSError as error:
        return True, None, f"{candidate}: {error}"
    stamp = info.st_ino, info.st_mtime_ns, info.st_size
    with _RESULT_END_CACHE_LOCK:
        cached = _RESULT_END_CACHE.get(candidate)
        if cached is not None and cached[0] == stamp:
            return True, cached[1], cached[2]
    try:
        payload = _read(candidate)
    except _UnreadableResult as error:
        entry: tuple[tuple[int, int, int], ResultEnd | None, str | None] = (stamp, None, str(error))
        found = True
    else:
        if payload is None:
            with _RESULT_END_CACHE_LOCK:
                _RESULT_END_CACHE.pop(candidate, None)
            return False, None, None
        entry = (stamp, result_end(payload), None)
        found = True
    with _RESULT_END_CACHE_LOCK:
        if len(_RESULT_END_CACHE) >= _RESULT_END_CACHE_LIMIT and candidate not in _RESULT_END_CACHE:
            _RESULT_END_CACHE.pop(next(iter(_RESULT_END_CACHE)))
        _RESULT_END_CACHE[candidate] = entry
    return found, entry[1], entry[2]


@load_breakdown.measure("result_state")
def result_state(path: pathlib.Path, end: ResultEnd, *, inspect_only: bool = False) -> result_types.ResultState:
    marker = _published(path, end)
    if inspect_only:
        try:
            metadata = marker.lstat()
        except FileNotFoundError:
            published = False
        except OSError:
            return "unreadable"
        else:
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != 0:
                return "unreadable"
            published = True
    else:
        published = marker.exists()
    unreadable: list[str] = []
    candidates = (path.with_suffix(f".{_suffix(end)}.json"), path)
    for candidate in candidates:
        found, observed_end, error = _cached_result_end(candidate)
        if not found:
            continue
        if error is not None:
            unreadable.append(error)
            continue
        if inspect_only and observed_end != end and (candidate == candidates[0] or observed_end is None):
            return "unreadable"
        if observed_end == end:
            if not published and not inspect_only:
                mark_published(path, end)
            return "published"
    if unreadable and (published or candidates[0].exists()):
        return "unreadable"

    return "consumed" if published else "unpublished"


def turn_result_state(path: pathlib.Path, turn_seq: int) -> result_types.ResultState:
    """終了時刻を知らない側が、そのturnの結果を公開したか・回収済みか・読めるかを返す。  pyfltr: allow-comment

    公開の印ごとに、終了別の原本（`<session>.<印>.json`）と通常名の原本を`result_state`の読取だけの判定と同じ基準で調べる。
    原本が無いか、通常名の原本が終了識別の揃った別の終了なら回収済みとし、
    原本が読めないか、通常名の原本の終了識別が欠けるか、終了別の原本の識別が印と違えば`unreadable`を返す。
    """
    states: list[result_types.ResultState] = []
    markers = published_markers_directory(path.parent, path.stem)
    for marker in markers.glob(f"{turn_seq}-*"):
        try:
            metadata = marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return "unreadable"
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != 0:
            return "unreadable"
        state: result_types.ResultState = "consumed"
        for candidate in (path.with_suffix(f".{marker.name}.json"), path):
            try:
                payload = _read(candidate)
            except _UnreadableResult:
                return "unreadable"
            if payload is None:
                continue
            end = result_end(payload)
            if end is not None and _suffix(end) == marker.name:
                state = "published"
                break
            if end is None or candidate != path:
                return "unreadable"
        states.append(state)
    return "published" if "published" in states else "consumed" if states else "unpublished"


def _owned(payload: dict[str, Any], owner: str) -> bool:
    recorded = payload.get("owner_status_file")
    return recorded == owner or (recorded is None and owner == "root.json")


def skip_missing_end(session_id: str, payload: Mapping[str, object], writer: str, reported: set[tuple[str, object]]) -> bool:
    """終了の種別（turn_seqとfinalized_at）を欠く結果を公開せず、sessionとturnごとに1回だけ診断を残す。  pyfltr: allow-comment

    1件の不整合で巡回全体を止めると、他のsessionの心拍・共有状態の保存と世代交代の公開まで止まる。
    公開済みの記録は変えず、終了時刻が付いた後の巡回で通常どおり公開する。
    """
    if result_end(payload) is not None:
        return False
    key = session_id, payload.get("turn_seq")
    if key not in reported:
        reported.add(key)
        _LOG.warning(
            "result_skipped_missing_end session_id=%s writer=%s status=%s turn_seq=%s finalized_at=%r: "
            "終了時刻の無い終了結果は公開できないため、このsessionの公開だけを見送り、他の保存を続けます。"
            "次の操作: 結果が要る委譲元は、このsession_idへagents_serverのsend_messageで続きを指示し、"
            "新しいturnの結果を受け取る。"
            "終了時刻が付かない原因は不具合なので、この行を添えてWIへ記録する",
            session_id,
            writer,
            payload.get("status"),
            payload.get("turn_seq"),
            payload.get("finalized_at"),
        )
    return True


def publish_result(path: pathlib.Path, payload: Mapping[str, object]) -> None:
    end = result_end(payload)
    if end is None:
        raise ValueError(
            f"{path}: 終了の種別（turn_seqとfinalized_at）の無い結果は公開できません。"
            "次の操作: 呼び出し側で公開の前にskip_missing_endを呼び、真なら公開を見送る"
        )
    with _locked(path.with_suffix(".publish.lock")):
        if _published(path, end).exists():
            return
        if next(_entries(path, end=end), None) is None:
            destination = path.with_suffix(f".{_suffix(end)}.json") if path.exists() else path
            if destination.exists():
                raise _UnreadableResult(f"{destination}: 既存の原本を上書きしません")
            atomic_write(destination, json.dumps(payload, ensure_ascii=False) + "\n")
        mark_published(path, end)


def discard_result(path: pathlib.Path, owner: str, end: ResultEnd) -> bool:
    with _locked(path.parent / f".{path.stem}.claim.lock"), _locked(path.with_suffix(".publish.lock")):
        unreadable: list[str] = []
        entry = next(_entries(path, end=end, unreadable=unreadable), None)
        if entry is None and (unreadable or _published(path, end).exists()):
            return False
        if entry is not None and not _owned(entry[1], owner):
            return False
        mark_published(path, end)
        if entry is not None:
            entry[0].unlink()
        return True


def discard_stopped_session(
    root_session_id: str,
    session_id: str,
    owner: str,
    *,
    through_turn: int,
    finalized_at: str | None,
    state_root: pathlib.Path | None,
    expected_owner: tuple[str | None, int | None],
) -> bool:
    if (
        not valid_session_id(root_session_id)
        or not valid_session_id(session_id)
        or not (owner.endswith(".json") and valid_session_id(owner[:-5]))
    ):
        raise ValueError("invalid stopped session identity")
    path = results_directory(root_session_id, state_root) / f"{session_id}.json"
    with (
        _locked(path.parent / f".{session_id}.claim.lock"),
        _locked(path.with_suffix(".publish.lock")),
        session_registry.registry_lock(session_id),
    ):
        current = session_registry.resolve(session_id)
        still_stopped = current.phase in session_registry.RELEASED_PHASES and expected_owner == (
            current.server_instance,
            current.recorded_turn_seq,
        )
        if still_stopped:
            release_wait_target(root_session_id, owner, session_id, state_root)
        forget_session = still_stopped
        for source, payload in _entries(path):
            if result_session_id(source) != session_id or not _owned(payload, owner):
                continue
            seq = payload.get("turn_seq")
            if isinstance(seq, int) and seq > through_turn:
                forget_session = False
                continue
            end = result_end(payload)

            if not still_stopped and (end is None or (seq == through_turn and end[1] != finalized_at)):
                continue
            if end is not None:
                mark_published(path, end)
            source.unlink()
            _LOG.info("result_deleted session_id=%s writer=%s collector=stop", path.stem, owner)
        if finalized_at is not None:
            mark_published(path, (through_turn, finalized_at))
        return forget_session


class ResultBeingCollected(ActionableError):
    pass


async def take_for_response(
    root_session_id: str,
    session_id: str,
    owner: str,
    *,
    collector: str,
    state_root: pathlib.Path | None,
    expected_turn_seq: int | None,
    expected_finalized_at: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not valid_session_id(session_id):
        raise ValueError(Check.MISTAKE.explain(f"invalid session_id: {session_id}"))
    path = results_directory(root_session_id, state_root) / f"{session_id}.json"
    with contextlib.ExitStack() as locks:

        def prepare() -> tuple[pathlib.Path, dict[str, Any]] | None:
            try:
                locks.enter_context(_locked(path.parent / f".{path.stem}.claim.lock", blocking=False))
                locks.enter_context(_locked(path.with_suffix(".publish.lock"), blocking=False))
            except BlockingIOError as error:
                raise ResultBeingCollected(
                    f"終了結果の公開または回収が進行中: {path.stem}",
                    next_action="先行する操作の後に`atk agents wait`で未受領の結果を回収する",
                ) from error
            turn_seq = _expected_turn(session_id, expected_turn_seq, state_root)
            unreadable: list[str] = []
            entry = _oldest_owned(path, owner, turn_seq, expected_finalized_at, unreadable=unreadable)
            if entry is None:
                if unreadable:
                    raise _UnreadableResult("; ".join(unreadable))
                return None
            for message in unreadable:
                _warn_unreadable(message)
            if (end := result_end(entry[1])) is not None:
                mark_published(path, end)
                if collector == AUTO_RESUME_COLLECTOR:
                    # 再開の前に止まれば委譲元へ届かないため、委譲元の回収と区別する。  pyfltr: allow-comment
                    _published(path, end).write_text(AUTO_RESUME_COLLECTOR, encoding="utf-8")
            return entry[0], project_retained_result(entry[1], state_root)

        try:
            entry = await run_file_operation(prepare)
        except ResultBeingCollected:
            raise
        except (OSError, UnicodeError, ValueError) as error:
            return None, str(error)
        if entry is None:
            return None, None
        source, payload = entry
        source.unlink()
        _LOG.info("result_deleted session_id=%s writer=%s collector=%s", path.stem, owner, collector)
        return payload, None


def read_retained_result(
    root_session_id: str,
    session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    owner_status_file: str | None = None,
    expected_turn_seq: int | None = None,
    expected_finalized_at: str | None = None,
) -> RetainedResult | None:
    if not valid_session_id(session_id):
        return None
    path = results_directory(root_session_id, state_root) / f"{session_id}.json"
    try:
        return min(
            (
                cast(RetainedResult, payload)
                for _, payload in _entries(path, expected_turn_seq=expected_turn_seq)
                if payload.get("status") in TERMINAL_STATUSES
                and (owner_status_file is None or _owned(payload, owner_status_file))
                and (expected_finalized_at is None or expected_finalized_at == payload.get("finalized_at"))
            ),
            key=lambda payload: result_end(payload) or (-1, ""),
            default=None,
        )
    except OSError, UnicodeError, ValueError:
        return None


def checked_result(payload: RetainedResult | None) -> ReadResult | None:
    if (
        not isinstance(payload, dict)
        or payload.get("status") not in TERMINAL_STATUSES
        or not isinstance(payload.get("agent_message"), str)
        or not isinstance(payload.get("turn_seq"), int)
        or isinstance(payload.get("turn_seq"), bool)
        or not isinstance(payload.get("finalized_at"), str)
    ):
        return None
    return cast(ReadResult, payload)


def _expected_turn(session_id: str, turn_seq: int | None, state_root: pathlib.Path | None) -> int | None:
    if turn_seq is None:
        resolution = session_registry.resolve(session_id, state_root=state_root)
        if resolution.phase is session_registry.Phase.RESUMING and resolution.resume_info is not None:
            return resolution.resume_info.turn_seq
    return turn_seq


def _oldest_owned(
    path: pathlib.Path,
    owner: str,
    turn_seq: int | None,
    finalized_at: str | None,
    *,
    unreadable: list[str],
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    end = (turn_seq, finalized_at) if turn_seq is not None and finalized_at is not None else None
    entries = (
        item for item in _entries(path, expected_turn_seq=turn_seq, end=end, unreadable=unreadable) if _owned(item[1], owner)
    )
    return min(entries, key=lambda item: result_end(item[1]) or (-1, ""), default=None)


def take_result(
    root_session_id: str,
    session_id: str,
    owner_status_file: str,
    *,
    collector: str,
    state_root: pathlib.Path | None = None,
    expected_turn_seq: int | None = None,
    expected_finalized_at: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    path = _queue_path(root_session_id, session_id, state_root)
    with _locked(path.parent / f".{session_id}.claim.lock"):
        queued, error = _peek(path, root_session_id, owner_status_file, state_root, expected_turn_seq, expected_finalized_at)
        if queued is None:
            return None, error
        if (error := _retire(queued, collector)) is not None:
            return None, error
    return project_retained_result(queued.payload, state_root), None


@dataclasses.dataclass(frozen=True)
class Queued:
    """待ち行列に置いたままの終了時の結果。案内を記録してから`retire_result`で消す。  pyfltr: allow-comment"""

    root_session_id: str
    session_id: str
    owner: str
    source: pathlib.Path
    payload: dict[str, Any]

    @property
    def end(self) -> ResultEnd | None:
        return result_end(self.payload)


def peek_result(
    root_session_id: str,
    session_id: str,
    owner_status_file: str,
    *,
    state_root: pathlib.Path | None = None,
    deadline: float | None = None,
) -> tuple[Queued | None, str | None]:
    """所有する最古の結果を待ち行列から消さずに返す。読めない原本は理由を返す。  pyfltr: allow-comment

    `deadline`までにロックを取れなければ`Busy`を送出する。
    """
    path = _queue_path(root_session_id, session_id, state_root)
    with _locked(path.parent / f".{session_id}.claim.lock", deadline=deadline):
        return _peek(path, root_session_id, owner_status_file, state_root, None, None)


def retire_result(queued: Queued, *, collector: str, deadline: float | None = None) -> str | None:
    """案内を記録した結果に回収済みの印を付け、原本が変わっていなければ消す。  pyfltr: allow-comment

    `deadline`までにロックを取れなければ`Busy`を送出する。残った原本は次の待機が記録の鍵を見て消す。
    """
    with _locked(queued.source.parent / f".{queued.session_id}.claim.lock", deadline=deadline):
        return _retire(queued, collector, deadline=deadline)


def _queue_path(root_session_id: str, session_id: str, state_root: pathlib.Path | None) -> pathlib.Path:
    if not valid_session_id(session_id):
        raise ValueError(Check.MISTAKE.explain(f"invalid session_id: {session_id}"))
    directory = results_directory(root_session_id, state_root)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{session_id}.json"


def _peek(
    path: pathlib.Path,
    root_session_id: str,
    owner: str,
    state_root: pathlib.Path | None,
    expected_turn_seq: int | None,
    expected_finalized_at: str | None,
) -> tuple[Queued | None, str | None]:
    finalized = expected_finalized_at if expected_turn_seq is not None else None
    unreadable: list[str] = []
    try:
        turn_seq = _expected_turn(path.stem, expected_turn_seq, state_root)
        chosen = _oldest_owned(path, owner, turn_seq, finalized, unreadable=unreadable)
    except (OSError, UnicodeError, ValueError) as exc:
        return None, str(exc)
    if chosen is None:
        return None, "; ".join(unreadable) if unreadable else None
    for message in unreadable:
        _warn_unreadable(message)
    return Queued(root_session_id, path.stem, owner, *chosen), None


def _retire(queued: Queued, collector: str, *, deadline: float | None = None) -> str | None:
    path = queued.source.parent / f"{queued.session_id}.json"
    with _locked(path.with_suffix(".publish.lock"), deadline=deadline):
        if (end := queued.end) is not None:
            mark_published(path, end)
        try:
            unchanged = _read(queued.source) == queued.payload
        except _UnreadableResult as error:
            return str(error)
        if unchanged:
            queued.source.unlink()
            _LOG.info("result_deleted session_id=%s writer=%s collector=%s", queued.session_id, queued.owner, collector)
    return None


def project_retained_result(payload: dict[str, Any], state_root: pathlib.Path | None) -> dict[str, Any]:
    from agent_toolkit._agents_server import handoff_next_action  # noqa: PLC0415

    session = payload.get("session")
    label = session.get("label") if isinstance(session, dict) else None
    if isinstance(label, str) and label:
        payload["label"] = label
    result = with_result_next_action(public_result(payload), label)
    next_action = handoff_next_action.result_next_action(result, state_root=state_root)
    if next_action is not None:
        result = append_result_next_action(result, next_action)
    return result


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")

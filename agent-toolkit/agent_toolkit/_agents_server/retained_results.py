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
from collections.abc import Generator, Iterator, Mapping
from typing import Any, NotRequired, TypedDict, cast

from agent_toolkit._agents_server import result_types
from agent_toolkit._agents_server.result_projection import (
    append_result_next_action,
    public_result,
    with_result_next_action,
)
from agent_toolkit._agents_server.shared_layout import (
    published_markers_directory,
    results_directory,
    valid_session_id,
)
from agent_toolkit._agents_server.turn_state import TERMINAL_STATUSES
from agent_toolkit._common import session_registry, status_reader
from agent_toolkit._common.file_lock import acquire_lock, acquire_until, release_lock
from agent_toolkit._common.rejection import Check

type ResultEnd = tuple[int, str]


class RetainedResult(TypedDict):
    status: status_reader.EndStatus
    session: NotRequired[object]
    owner_status_file: NotRequired[object]
    turn_seq: NotRequired[Any]
    finalized_at: NotRequired[Any]
    agent_message: NotRequired[Any]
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
        return _peek(path, root_session_id, owner_status_file, state_root)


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
) -> tuple[Queued | None, str | None]:
    unreadable: list[str] = []
    try:
        resolution = session_registry.resolve(path.stem, state_root=state_root)
        resuming = resolution.resume_info if resolution.phase is session_registry.Phase.RESUMING else None
        turn_seq = None if resuming is None else resuming.turn_seq
        entries = (item for item in _entries(path, expected_turn_seq=turn_seq, unreadable=unreadable) if _owned(item[1], owner))
        chosen = min(entries, key=lambda item: result_end(item[1]) or (-1, ""), default=None)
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

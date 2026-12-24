"""配送の保証は「失わない（at-least-once）」である。
出力の後・追記の前に止まった待機の項目は次の待機が案内し直すため、その場合に限り重複する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import pathlib
from collections.abc import Generator, Iterable, Mapping
from typing import Any, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common import json_lines
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, acquire_until, release_lock
from agent_toolkit._common.wi_layout import DATED_NAME

FILE_NAME = "journal.jsonl"
DIRECTORY_NAME = "wait-journal"
SAVED_BODY_RECEIPT_KEY = "saved_body_receipt"
NOTICE_WIS_KEY = "notice_wis"
COMPACT_ENTRIES = 4096
COMPACT_BYTES = 384 * 1024
KEEP_ENTRIES = 1024
KEEP_BYTES = 128 * 1024
FOLDED_LIMIT = 8192


class Busy(OSError):
    pass


def journal_path(root_session_id: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return shared_layout.status_directory(root_session_id, state_root) / DIRECTORY_NAME / FILE_NAME


def is_journal_path(path: pathlib.Path) -> bool:
    return (
        path.name == FILE_NAME
        and path.parent.name == DIRECTORY_NAME
        and shared_layout.valid_session_id(path.parent.parent.name)
        and path.parent.parent.parent.name == "agents-server"
    )


def reference(path: pathlib.Path, seq: int) -> str:
    return f"{path}#{seq}"


def parse_reference(value: object) -> tuple[pathlib.Path, int] | None:
    if not isinstance(value, str):
        return None
    path, marker, seq = value.rpartition("#")
    if not marker or not seq.isdigit() or not pathlib.Path(path).is_absolute():
        return None
    return pathlib.Path(path), int(seq)


def end_key(session_id: str, end: tuple[int, str] | None) -> str:
    return f"end:{session_id}:{end[0]}:{end[1]}" if end is not None else f"end:{session_id}:unknown"


def _fold(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


class Entry(TypedDict):
    seq: int
    recipient: NotRequired[object]
    keys: list[object]
    row: dict[str, Any]


class WrittenEntry(TypedDict):
    seq: int
    at: str
    keys: list[str]
    recipient: str | None
    row: dict[str, Any]


class Folded(TypedDict):
    folded: list[str]


def _is_entry(value: dict[str, Any]) -> TypeGuard[Entry]:
    return isinstance(value.get("seq"), int) and isinstance(value.get("keys"), list) and isinstance(value.get("row"), dict)


class Snapshot:
    def __init__(self, entries: list[Entry], folded: list[str]) -> None:
        self.entries = entries
        self.folded = folded
        self._keys = {key for entry in entries for key in entry["keys"] if isinstance(key, str)}
        self._folded = set(folded)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self._keys or _fold(key) in self._folded)


def read(path: pathlib.Path) -> Snapshot:
    """末尾は追記の途中で止まった行で、出力の前に止まったか、出力後の追記で止まった案内であり、案内済みとして扱わない。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Snapshot([], [])
    entries: list[Entry] = []
    folded: list[str] = []
    for line in json_lines.split_lines(data[: data.rfind(b"\n") + 1].decode("utf-8", errors="replace")):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        if isinstance(value.get("folded"), list):
            folded = [key for key in value["folded"] if isinstance(key, str)]
        elif _is_entry(value):
            entries.append(value)
    return Snapshot(entries, folded)


def entries(path: pathlib.Path) -> list[Entry]:
    return read(path).entries


def find(path: pathlib.Path, seq: int) -> Entry | None:
    return next((entry for entry in entries(path) if entry["seq"] == seq), None)


@contextlib.contextmanager
def locked(
    root_session_id: str, state_root: pathlib.Path | None = None, *, deadline: float | None = None
) -> Generator[pathlib.Path]:
    path = journal_path(root_session_id, state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{FILE_NAME}.lock").open("a+b") as lock:
        if deadline is None:
            acquire_lock(lock, blocking=True)
        else:
            try:
                acquire_until(lock, deadline, target=str(path))
            except OSError as error:
                raise Busy(str(error)) from error
        try:
            yield path
        finally:
            release_lock(lock)


class Writer:
    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        _truncate_torn_tail(path)
        self._snapshot = read(path)
        self._last = max((entry["seq"] for entry in self._snapshot.entries), default=0)
        self._added: list[WrittenEntry] = []
        self._added_keys: set[str] = set()

    def announced(self, keys: list[str]) -> bool:
        return bool(keys) and all(key in self._snapshot or key in self._added_keys for key in keys)

    def add(self, keys: list[str], row: Mapping[str, Any], *, recipient: str | None) -> int:
        self._last += 1
        now = datetime.datetime.now().astimezone().isoformat()
        self._added.append({"seq": self._last, "at": now, "keys": keys, "recipient": recipient, "row": dict(row)})
        self._added_keys.update(keys)
        return self._last

    def flush(self) -> None:
        if not self._added:
            return
        current = self._snapshot.entries
        added_text = "".join(_line(entry) for entry in self._added)
        size = self.path.stat().st_size if self.path.exists() else 0
        if len(current) + len(self._added) <= COMPACT_ENTRIES and size + len(added_text.encode("utf-8")) <= COMPACT_BYTES:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(added_text)
                stream.flush()
                os.fsync(stream.fileno())
        else:
            atomic_write(self.path, _compacted(self._snapshot, self._added), fsync=True)
        self._snapshot = read(self.path)
        self._added = []
        self._added_keys = set()


def record(
    root_session_id: str,
    items: Iterable[tuple[list[str], Mapping[str, Any]]],
    *,
    recipient: str | None,
    state_root: pathlib.Path | None = None,
    deadline: float | None = None,
) -> list[int]:
    with locked(root_session_id, state_root, deadline=deadline) as path:
        writer = Writer(path)
        seqs = [writer.add(keys, row, recipient=recipient) for keys, row in items if not writer.announced(keys)]
        writer.flush()
        return seqs


def _compacted(snapshot: Snapshot, added: list[WrittenEntry]) -> str:
    kept: list[WrittenEntry | Entry] = list(added)
    budget = KEEP_BYTES - sum(len(_line(entry).encode("utf-8")) for entry in added)
    older = list(snapshot.entries)
    while older and len(kept) < KEEP_ENTRIES:
        size = len(_line(older[-1]).encode("utf-8"))
        if size > budget:
            break
        budget -= size
        kept.insert(0, older.pop())
    evicted = (_fold(key) for entry in older for key in entry["keys"] if isinstance(key, str))
    folded = list(dict.fromkeys([*snapshot.folded, *evicted]))[-FOLDED_LIMIT:]
    header = _line({"folded": folded}) if folded else ""
    return header + "".join(_line(entry) for entry in kept)


def _truncate_torn_tail(path: pathlib.Path) -> None:
    try:
        with path.open("r+b") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size == 0:
                return
            stream.seek(size - 1)
            if stream.read(1) == b"\n":
                return
            stream.seek(0)
            complete = stream.read().rfind(b"\n") + 1
            stream.truncate(complete)
            stream.flush()
            os.fsync(stream.fileno())
    except FileNotFoundError:
        return


def _line(entry: Entry | WrittenEntry | Folded) -> str:
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"


def previous_completed_body(path: pathlib.Path, session_id: str, turn_seq: int) -> str | None:
    found = None
    for entry in entries(path):
        row = entry["row"]
        turn = row.get("turn_seq")
        if (
            row.get("session_id") == session_id
            and row.get("status") == "completed"
            and isinstance(turn, int)
            and turn < turn_seq
        ):
            body = row.get("agent_message_path")
            found = body if isinstance(body, str) and body else found
    return found


def assignment_wis(body: str) -> frozenset[str]:
    fields = iter(line.rstrip() for line in body.strip("\r\n").splitlines())
    line = next(fields, "")
    names: set[str] = set()
    if line == "計画検査完了":
        from agent_toolkit._atk import lane_report

        report = lane_report.returned_report(list(fields), "plan_ready")
        names.update(report.wis if report is not None else ())
    else:
        prefix = "受領WI: "
        while line.startswith(prefix):
            names.add(line.removeprefix(prefix).strip("`"))
            line = next(fields, "")
    return frozenset(name for name in names if DATED_NAME.fullmatch(name))


def assignment_notice_body(session_id: str, body: str) -> str:
    start = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session_id}">\n'
    end = "</atk-auto>"
    body = body.rstrip()
    return body.removeprefix(start).removesuffix(end) if body.startswith(start) and body.endswith(end) else ""

"""子孫の多い記録の推定費用は、家族の全記録（数百MB）の全行を解析して求めるため、記録が1行増えるたびに数秒から十
数秒かかる。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import threading
import typing
import zlib

from agent_toolkit._common import display_time, record_rows
from agent_toolkit._common import record_metadata_scan as _scan
from agent_toolkit._common import session_family as _family
from agent_toolkit._common.agy_records import is_agy_entry, normalize_entries
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.record_operations import ToolCall, codex_call, codex_result, completed_item, token_count
from agent_toolkit._common.record_rows import is_codex_event

logger = logging.getLogger(__name__)

_VERSION = 4
"""残す項目を変えたら上げ、前のバージョンの縮約記録を作り直す。 pyfltr: allow-comment(判断の理由)"""

_HEAD_BYTES = 4096
_TAIL_BYTES = 64
"""全体を比べると家族の全記録を読み直すことになるため、先頭（記録の開始行）と解析済み部分の末尾だけを保存時と比べる。
pyfltr: allow-comment(判断の理由)
"""

_MAX_FILES = 20_000
"""保存先に残す縮約記録の件数の上限。serveの背景の算出は一覧の2000件の家族を対象にするため、その記録数を十分に収める。
pyfltr: allow-comment(判断の理由)
"""

_MAX_MEMORY_ENTRIES = 400_000

_LAUNCH_TOOL_NAMES = _scan._AGENTS_SERVER_TOOL_NAMES | _scan._ASYNC_START_TOOLS.keys() | {"invoke_subagent"}
_KEPT_TYPES = frozenset({"cost-state", "queue-operation"})
_DETECTED_TYPES = frozenset({record_rows.CODEX_EVENT, record_rows.CODEX_ITEM, "user", "assistant"})


def _base(entry: dict[str, typing.Any]) -> dict[str, typing.Any]:
    kept = {"type": entry.get("type")}
    for key in ("timestamp", record_rows.SIDECHAIN, "sessionID", record_rows.COPY):
        if key in entry:
            kept[key] = entry[key]
    return kept


def _notification_texts(raw: bytes, content: typing.Any) -> list[str]:
    if b"<task-notification" not in raw:
        return []
    return [text for text in _family._text_blocks(content) if "<task-notification" in text]


def _launch_block(block: typing.Any, *, may_launch: bool) -> dict[str, typing.Any] | None:
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return None
    kept = {"type": "tool_use", "id": block.get("id"), "name": block.get("name")}
    if block.get("name") in _LAUNCH_TOOL_NAMES:
        return kept
    if may_launch and _scan._start_operations(ToolCall(block.get("id"), block.get("name"), block.get("input"), block)):
        return {**kept, "input": block["input"]}
    return None


def _slim_entry(raw: bytes, entry: dict[str, typing.Any], calls: set[str]) -> dict[str, typing.Any] | None:
    if b"SubAgentActivity" in raw:
        return entry
    kind = entry.get("type")
    if is_agy_entry(entry) or kind == "agent_toolkit_input" or isinstance(entry.get("sessionID"), str) or kind in _KEPT_TYPES:
        return entry
    payload = entry.get("payload")
    if isinstance(payload, dict):
        return _slim_codex(entry, payload, calls)
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    texts = _notification_texts(raw, content)
    if kind == "assistant":
        may_launch = _scan.CLI_START.encode() in raw
        blocks = [
            kept
            for block in (content if isinstance(content, list) else ())
            if (kept := _launch_block(block, may_launch=may_launch)) is not None
        ]
        calls.update(block["id"] for block in blocks if isinstance(block.get("id"), str))
        if not blocks and not texts and not isinstance(message.get("usage"), dict):
            return None
        kept = {key: message[key] for key in ("id", "model", "usage") if key in message}
        kept["content"] = [*blocks, *({"type": "text", "text": text} for text in texts)]
        return {**_base(entry), "message": kept}
    if kind == "user" and isinstance(content, list):
        results = {
            block.get("tool_use_id") for block in content if isinstance(block, dict) and block.get("type") == "tool_result"
        }
        if results & calls:
            return entry
    if texts and kind in {"user", "assistant"}:
        return {**_base(entry), "message": {"content": [{"type": "text", "text": text} for text in texts]}}
    return None


def _slim_codex(entry: dict[str, typing.Any], payload: dict[str, typing.Any], calls: set[str]) -> dict[str, typing.Any] | None:
    kind = entry.get("type")
    if kind == "session_meta":
        return {**_base(entry), "payload": {"id": payload.get("id")}}
    if kind == "turn_context":
        return {**_base(entry), "payload": {"model": payload.get("model")}}
    if is_codex_event(entry) and token_count(payload) is not None:
        info = payload.get("info")
        if isinstance(info, dict):
            info = {key: info[key] for key in ("last_token_usage", "total_token_usage") if key in info}
        return {**_base(entry), "payload": {"type": payload["type"], "info": info}}
    if is_codex_event(entry) and completed_item(payload) is not None:
        return entry if _scan._codex_mcp_start_item(entry) is not None else None
    call = codex_call(payload)
    if (
        call is not None
        and call.identifier is not None
        and (call.name in _scan._AGENTS_SERVER_TOOL_NAMES or _scan._start_operations(call))
    ):
        calls.add(call.identifier)
        return entry
    result = codex_result(payload)
    if result is not None and result.call_id in calls:
        return entry
    return None


class _StoredSlim(typing.TypedDict):
    version: int
    path: str
    size: int
    mtime_ns: int
    offset: int
    head: str
    tail: str
    lines: int
    last_timestamp: str | None
    calls: list[str]
    seen: list[str]
    entries: list[tuple[int, dict[str, typing.Any]]]


@dataclasses.dataclass
class _Slim:
    size: int
    mtime_ns: int
    offset: int
    head: bytes
    tail: bytes
    lines: int
    last_timestamp: str | None
    calls: set[str]
    seen: set[str]
    entries: list[tuple[int, dict[str, typing.Any]]]

    def to_bytes(self, path: str) -> bytes:
        payload: _StoredSlim = {
            "version": _VERSION,
            "path": path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "offset": self.offset,
            "head": self.head.hex(),
            "tail": self.tail.hex(),
            "lines": self.lines,
            "last_timestamp": self.last_timestamp,
            "calls": sorted(self.calls),
            "seen": sorted(self.seen),
            "entries": self.entries,
        }

        return zlib.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), 1)

    @classmethod
    def from_bytes(cls, data: bytes, path: str) -> _Slim | None:
        try:
            payload = json.loads(zlib.decompress(data))
        except ValueError, zlib.error:
            return None
        if not isinstance(payload, dict) or payload.get("version") != _VERSION or payload.get("path") != path:
            return None
        try:
            return cls(
                size=payload["size"],
                mtime_ns=payload["mtime_ns"],
                offset=payload["offset"],
                head=bytes.fromhex(payload["head"]),
                tail=bytes.fromhex(payload["tail"]),
                lines=payload["lines"],
                last_timestamp=payload["last_timestamp"],
                calls=set(payload["calls"]),
                seen=set(payload["seen"]),
                entries=[(int(line), entry) for line, entry in payload["entries"]],
            )
        except KeyError, TypeError, ValueError:
            return None


class SlimRecordStore:
    def __init__(self, directory: pathlib.Path | None) -> None:
        self._directory = directory
        self._lock = threading.Lock()
        self._memory: collections.OrderedDict[str, _Slim] = collections.OrderedDict()
        self._memory_entries = 0
        self.located: dict[str, tuple[pathlib.Path, _family._Runtime]] = {}

    def prune(self) -> None:
        if self._directory is None:
            return
        try:
            files = [(entry.stat().st_mtime_ns, entry.path) for entry in os.scandir(self._directory) if entry.is_file()]
        except FileNotFoundError:
            return
        except OSError as error:
            logger.warning(
                "推定費用の縮約記録の保存先を読めないため、件数の上限を超えた古い縮約記録を消さずに続けます: %s: %s。"
                "保存先ディレクトリの読取権限を確認してください",
                self._directory,
                error,
            )
            return
        files.sort()
        for _, file in files[: max(0, len(files) - _MAX_FILES)]:
            try:
                os.unlink(file)
            except FileNotFoundError:
                continue
            except OSError as error:
                logger.warning(
                    "推定費用の古い縮約記録を消せません: %s: %s。保存先ディレクトリの書込権限を確認してください", file, error
                )
                return

    @property
    def directory(self) -> pathlib.Path | None:
        return self._directory

    def loader(self, raw_path: str) -> _family._RecordLoad:
        records = self.records(raw_path)
        if records is None:
            return _family._load_records_checked(raw_path)
        return _family._RecordLoad(records)

    def records(self, raw_path: str) -> list[_family._Record] | None:
        path = pathlib.Path(raw_path)
        try:
            st = os.stat(path)
        except OSError:
            return None
        slim = self._current(raw_path, path, st)
        if slim is None:
            return None
        entries = normalize_entries([entry for _, entry in slim.entries])
        return [_family._Record(line, "", entry) for (line, _), entry in zip(slim.entries, entries, strict=True)]

    def _current(self, raw_path: str, path: pathlib.Path, st: os.stat_result) -> _Slim | None:
        with self._lock:
            slim = self._memory.get(raw_path)
        if slim is None:
            slim = self._read_saved(raw_path)
        if slim is not None and (slim.size, slim.mtime_ns) == (st.st_size, st.st_mtime_ns):
            self._remember(raw_path, slim)
            return slim
        updated = self._extend(path, slim, st) if slim is not None else None
        if updated is None:
            updated = self._extend(path, None, st)
        if updated is None:
            return None
        self._remember(raw_path, updated)
        self._save(raw_path, updated)
        return updated

    def _extend(self, path: pathlib.Path, previous: _Slim | None, st: os.stat_result) -> _Slim | None:
        start = previous.offset if previous is not None else 0
        try:
            with path.open("rb") as stream:
                if previous is not None:
                    if st.st_size <= start or stream.read(len(previous.head)) != previous.head:
                        return None
                    stream.seek(start - len(previous.tail))
                    if stream.read(len(previous.tail)) != previous.tail:
                        return None
                data = stream.read()
        except OSError:
            return None
        if data and not data.endswith(b"\n"):
            return None
        slim = (
            dataclasses.replace(previous, calls=set(previous.calls), seen=set(previous.seen), entries=list(previous.entries))
            if previous is not None
            else _Slim(0, 0, 0, b"", b"", 0, None, set(), set(), [])
        )
        skipped: list[record_rows.Skipped] = []
        for row in record_rows.rows(data, skipped=skipped):
            entry = _family._analysis_entry(row.entry)
            kept = _slim_entry(row.raw, entry, slim.calls)
            kind = entry.get("type")
            if "timestamp" in entry and display_time.parse_or_utc(entry["timestamp"]) is not None:
                slim.last_timestamp = entry["timestamp"]
            elif kind == "cost-state" and slim.last_timestamp is not None:
                kept = {**entry, "timestamp": slim.last_timestamp}
            if kept is None and (not slim.entries or (kind in _DETECTED_TYPES and kind not in slim.seen)):
                kept = _base(entry)
            if isinstance(kind, str):
                slim.seen.add(kind)
            if kept is not None:
                slim.entries.append((slim.lines + row.number, kept))
        if record_rows.lost(skipped):
            return None
        slim.lines += data.count(b"\n")
        end = start + len(data)
        whole_tail = (previous.tail if previous is not None else b"") + data
        slim.offset = end
        if len(slim.head) < _HEAD_BYTES:
            slim.head = (slim.head + data)[:_HEAD_BYTES]
        slim.tail = whole_tail[-_TAIL_BYTES:]
        slim.size, slim.mtime_ns = st.st_size, st.st_mtime_ns
        return slim

    def _remember(self, raw_path: str, slim: _Slim) -> None:
        with self._lock:
            previous = self._memory.pop(raw_path, None)
            if previous is not None:
                self._memory_entries -= len(previous.entries)
            self._memory[raw_path] = slim
            self._memory_entries += len(slim.entries)
            while self._memory_entries > _MAX_MEMORY_ENTRIES and len(self._memory) > 1:
                _, dropped = self._memory.popitem(last=False)
                self._memory_entries -= len(dropped.entries)

    def _file(self, raw_path: str) -> pathlib.Path | None:
        if self._directory is None:
            return None
        return self._directory / f"{hashlib.sha256(raw_path.encode('utf-8')).hexdigest()}.json.z"

    def _read_saved(self, raw_path: str) -> _Slim | None:
        file = self._file(raw_path)
        if file is None:
            return None
        try:
            data = file.read_bytes()
        except OSError:
            return None
        return _Slim.from_bytes(data, raw_path)

    def _save(self, raw_path: str, slim: _Slim) -> None:
        file = self._file(raw_path)
        if file is None:
            return
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(file, slim.to_bytes(raw_path))
        except OSError as error:
            logger.warning(
                "推定費用の縮約記録を保存できないため、serveの再起動後はこの記録を全行から解析し直します: %s: %s。"
                "保存先ディレクトリの書込権限と空き容量を確認してください",
                file,
                error,
            )

import asyncio
import collections
import dataclasses
import datetime
import json
import logging
import math
import os
import pathlib
import re
import threading
import time
import typing

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._atk.serve import session_costs as _session_costs
from agent_toolkit._atk.serve import session_watch
from agent_toolkit._atk.serve.notice_queue import NoticeQueue
from agent_toolkit._atk.ssh import remote as _atk_serve_remote
from agent_toolkit._common import (
    agents_server_tools,
    display_time,
    message_format,
    session_conversation_rows,
    session_cost_slim,
)
from agent_toolkit._common.record_rows import is_sidechain
from agent_toolkit._common.send_to_user import UNKNOWN_DELIVERY_ACTION

if typing.TYPE_CHECKING:
    from agent_toolkit._atk.serve.sessions_remote import RemoteSessionClient


MAX_LIST_ENTRIES = 2000


# ウォッチドッグは監視の追加失敗を通知しないため、取りこぼした変更もこの間隔で全件走査に反映する。
# pyfltr: allow-comment(外部制約)
LOCAL_LIST_REUSE_SEC = 60.0


DETAIL_RECORD_BYTES = 4 * 1024 * 1024
DETAIL_CACHE_ENTRIES = 8


def read_record_tail(path: pathlib.Path) -> tuple[bytes, int]:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = max(0, size - DETAIL_RECORD_BYTES)
        stream.seek(max(0, offset - 1))
        boundary = stream.read(1) if offset else b"\n"
        data = stream.read(min(size, DETAIL_RECORD_BYTES))
    if boundary != b"\n":
        skipped = data.find(b"\n") + 1
        if not skipped:
            skipped = len(data)
        offset += skipped
        data = data[skipped:]
    return data, offset


PENDING_RECORDS_LIMIT = 16


STDERR_EXCERPT_MAX_CHARS = _atk_serve_remote.STDERR_EXCERPT_MAX_CHARS


# リモートヘルパーの操作ごとの上限秒。常駐接続のRPCと単発SSHで同じ値を使う。
# `list`は全記録を走査し、常駐ヘルパーの最初の要求と単発SSHでは所要時間が記録量に比例する。
# 300秒は、2026-10-07に走査対象約3,600件・約6GBのホストで、走査を1回読みへ改める前の単発`list`が
# 負荷平均1前後で28.7秒、7前後で56.6秒かかった観測に、低性能のホストと記録の増加を見込んだ値とする。
# 上限を外すと、応答しないヘルパーで取得が終わらない。
# `read`は記録1件の読み取りで、記録量に比例しない。 pyfltr: allow-comment(判断の理由)
OPERATION_TIMEOUT_SEC = {
    "list": 300.0,
    "read": 30.0,
    "search": 30.0,
    "agents-list": 15.0,
    place_status.RUNNING_OPERATION: place_status.RUNNING_SECONDS,
    "process-loop-status": 60.0,
    "process-loop-transcript": 30.0,
    "process-loop-reports": 30.0,
    "process-loop-directives": 30.0,
    "process-loop-repositories": 60.0,
    "process-loop-drain": 60.0,
    "process-loop-glatasks": 60.0,
}


SEARCH_SCAN_SEC = 20.0
"""1回の検索で記録を読む秒数。`OPERATION_TIMEOUT_SEC`の`search`より短くし、読み残しの一覧が接続元の打ち切りより先に届くようにする。
同じ長さにすると、記録の多い端末では接続元が先に打ち切り、毎回最初から読み直して終わらない。 pyfltr: allow-comment(判断の理由)
"""


# 全件を走査する操作は、RPCの期限を超えても単発SSHへ切り替えない。
# 単発SSHは同じ走査を索引のないプロセスで最初からやり直すためRPCより先に終わらず、
# 打ち切られずに走査を続ける常駐ヘルパーとCPUを奪い合う。 pyfltr: allow-comment(判断の理由)
_NO_FALLBACK_ON_RPC_TIMEOUT = frozenset({"list", "search"})


SEARCH_BATCH_START_SEC = 10.0
"""読み残しを分けて頼む検索で、次の組を始めてよい秒数。最後の組が`search`の上限まで掛かっても、画面の打ち切り
（`static/read_status.js`の45秒）より先に、そこまでの結果と残りの一覧を返す。 pyfltr: allow-comment(連動先)
"""


REMOTE_LIST_WAIT_SEC = 3.0
"""前回の一覧がある時に、別の端末の一覧を待つ秒数。再起動の直後は、記録の多い端末の走査が40秒を超える（2026-12-27に41.6秒）。
平常時は約2秒で返る。 pyfltr: allow-comment(判断の理由)
"""


REMOTE_LIST_LATE_REUSE_SEC = 5.0
"""遅れて届いた一覧を、画面へ知らせた後の読み直しに使う秒数。読み直しのたびに取り直すと、また遅れて知らせることを繰り返す。
pyfltr: allow-comment(判断の理由)
"""


REMOTE_LIST_SAVE_SEC = 300.0


REMOTE_STREAM_LIMIT_BYTES = 128 * 1024 * 1024


BACKOFF_INITIAL_SEC = 1.0


BACKOFF_MAX_SEC = 30.0
SHOWN_FAILURES = 2
"""1回だけの失敗は次の取り直しで回復することが多い。
WIのGit同期の失敗を示す回数（`static/wi.js`）とそろえる。 pyfltr: allow-comment(連動先)
"""


def failure_level(failures: int) -> int:
    return logging.WARNING if failures >= SHOWN_FAILURES else logging.INFO


REMOTE_BOOTSTRAP = _atk_serve_remote.SESSIONS_BOOTSTRAP


SshRunner = typing.Callable[[str, str, list[str]], typing.Awaitable[str]]


@dataclasses.dataclass(frozen=True, slots=True)
class SessionSummary:
    engine: str
    host: str
    cwd: str | None
    first_user_message: str | None
    session_id: str
    path: str
    started_at: str | None
    updated_at: str | None
    size: int | None
    warning: str | None = None
    parent_path: str | None = None
    label: str | None = None

    def to_json(self) -> dict[str, typing.Any]:
        result = dataclasses.asdict(self)
        if self.started_at:
            result["started_at"] = display_time.local_iso(self.started_at)
        return result


# 記録の行にそのままの並びで残る文字だけの並び。JSONの区切りとエスケープ、整形で変わる空白、復号の置換文字を除く。
# pyfltr: allow-comment(外部制約)
_LITERAL_RUN = re.compile(r"""[^\s\x00-\x1f"\\/{}\[\],:\ufffd]+""")
_CASELESS_RUN = re.compile(r"[\u3041-\u9fff]+")
_NUMBER_LIKE = re.compile(r"[0-9e.+-]+")
# 表示の整形が足す語。記録の行には無いことがある。 `session_record_format`の`detail`と合わせる。 pyfltr: allow-comment(連動先)
_ADDED_WORDS = ("commandexecution", "infinity", "input", "is_error", "window_number", "true", "false", "null", "nan")


def _line_filter(query: str) -> typing.Callable[[bytes], bool]:
    """検索語を含みえない行を、JSONとして読まずに見分ける関数を返す。含みうる行は必ず真にする。 pyfltr: allow-comment(判断の理由)"""
    literal = max(_LITERAL_RUN.findall(query), key=len, default="")
    if not literal or _NUMBER_LIKE.fullmatch(literal) or any(literal in word for word in _ADDED_WORDS):
        return lambda _raw: True
    caseless = max(_CASELESS_RUN.findall(literal), key=len, default="").encode()

    def may_match(raw: bytes) -> bool:
        # 続けて送った指示の本文は、区切りなしでつないで表示する。 pyfltr: allow-comment(外部制約)
        if b"\\u" in raw or b"queued_command" in raw:
            return True
        return caseless in raw if caseless else literal in raw.decode("utf-8", "replace").casefold()

    return may_match


def record_matches(path: pathlib.Path, engine: str, query: str, *, deadline: float) -> bool:
    may_match = _line_filter(query)
    with path.open("rb") as stream:
        for raw in stream:
            if time.monotonic() >= deadline:
                raise TimeoutError("記録の検索が上限時間に達しました")
            if not may_match(raw):
                continue
            records, _ = session_record_format.parse_records(raw)
            for event in session_record_format.record_events(
                engine, records, subagent=session_record_format.is_subagent_record(path)
            ):
                body = event.text or (json.dumps(event.detail, ensure_ascii=False, indent=2) if event.detail else "")
                if query in (event.name or "").casefold() or query in body.casefold():
                    return True
    return False


def _isoformat(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(epoch).astimezone().isoformat()


_REPORT_UNAVAILABLE = (
    "本文は表示されていない。同じ本文を最終応答に書く",
    "Codexには会話内modが無く、本文を表示できない。同じ本文を最終応答に書く",
)


def _json_object(value: typing.Any) -> dict[str, typing.Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def report_message(event: session_record_format.SessionEvent) -> str | None:
    if event.kind != "tool_call" or not agents_server_tools.is_send_to_user_tool(event.name):
        return None
    arguments = _json_object((event.detail or {}).get("input"))
    body = arguments.get("message") if arguments else None
    return body if isinstance(body, str) else None


def _report_status(event: session_record_format.SessionEvent | None) -> str:
    if event is None:
        return "unknown"
    text = event.text or ""
    data = _json_object(text)
    if data is not None and data.get("ok") is True:
        return "delivered"
    if UNKNOWN_DELIVERY_ACTION in text:
        return "unknown"
    if any(message in text for message in _REPORT_UNAVAILABLE):
        return "unavailable"
    if data is not None or (event.detail or {}).get("is_error") is True or text.startswith("Permission denied"):
        return "rejected"
    return "unknown"


def _detail_events(
    events: list[session_record_format.SessionEvent],
    *,
    delegated: bool = False,
) -> tuple[list[dict[str, typing.Any]], list[dict[str, typing.Any]]]:
    results = {
        event.call_id: (index, event) for index, event in enumerate(events) if event.kind == "tool_result" and event.call_id
    }
    display = [event.to_json() for event in events]
    conversation = []
    delegation = delegated
    for index, event in enumerate(events):
        text, kind = event.text or "", event.kind
        line = event.line if event.line is not None else index + 1
        item: dict[str, typing.Any] = {
            "source_index": index,
            "record": "record",
            "line": line,
            "timestamp": display[index]["timestamp"],
            "kind": kind,
            "text": text,
            "call_id": event.call_id,
        }
        if kind in {"user", "assistant"}:
            item.update(kind="utterance", role=kind)
        elif kind == "injected" and event.initial_work and (request := message_format.delegation_delivery_body(text)):
            item.update(kind="delegation-request", text=request)
            delegation = True
        elif kind == "tool_call":
            raw = (event.detail or {}).get("input")
            body = report_message(event)
            if body is not None:
                result_entry = results.get(event.call_id) if event.call_id is not None else None
                result_index, result = result_entry if result_entry is not None else (None, None)
                display[index].update(
                    kind="user_report", text=body, delivery_status=_report_status(result), result_index=result_index
                )
                if result_index is not None:
                    display[result_index]["report_index"] = index
                item.update(kind="utterance", role="assistant", text=body, delivery="send_to_user")
            else:
                item.update(kind="tool-call", tool=event.name, text=json.dumps(raw, ensure_ascii=False))
        elif kind == "tool_result":
            item["kind"] = "tool-failure" if (event.detail or {}).get("is_error") is True else "tool-result"
        conversation.append(item)
    for entry in display:
        entry["user_navigation"] = entry["kind"] == "user" and not delegation
    selected, _ = session_conversation_rows.compact_assistant_reports(conversation)
    if delegation and selected:
        rows = session_conversation_rows.delegate_rows(selected)
    else:
        rows = [
            row
            for turn in session_conversation_rows.main_turns(selected)
            for row in session_conversation_rows.main_turn_rows(turn)
        ]
    return display, [{"index": row.source_index, "label": row.prefix, "text": row.text, "rank": row.rank} for row in rows]


def build_detail(
    engine: str,
    records: list[dict[str, typing.Any]],
    *,
    broken_lines: int,
    subagents: list[dict[str, typing.Any]] | None,
    subagents_unavailable: bool,
) -> dict[str, typing.Any]:
    messages = [record for record in records if record.get("type") in {"user", "assistant"}]
    delegated = engine == "claude" and bool(messages) and all(is_sidechain(record) for record in messages)
    events, totals = (
        session_record_format.claude_events(record for record in records if delegated or not is_sidechain(record))
        if engine == "claude"
        else session_record_format.codex_events(records)
    )
    display, conversation = _detail_events(events, delegated=delegated)
    return {
        "engine": engine,
        "events": display,
        "conversation": conversation,
        "usage": totals,
        "subagents": subagents,
        "subagents_unavailable": subagents_unavailable,
        "broken_lines": broken_lines,
    }


def _started_at(engine: str, records: list[dict[str, typing.Any]]) -> str | None:
    if engine == "codex":
        started = session_record_format.codex_metadata(records).get("started_at")
        if isinstance(started, str):
            return display_time.local_iso(started)
    for record in records:
        timestamp = record.get("timestamp")
        if isinstance(timestamp, str):
            return display_time.local_iso(timestamp)
    return None


@dataclasses.dataclass
class SessionsContext:
    hostname: str
    claude_home: pathlib.Path
    codex_home: pathlib.Path
    remote_hosts: tuple[str, ...]
    runner: SshRunner
    state: SessionsState

    state_dir: pathlib.Path | None = None


@dataclasses.dataclass(slots=True)
class _LocalListCache:
    tracker: session_watch.RecordChangeTracker
    entries: list[SessionSummary]

    scanned_at: float


type HostSessions = tuple[list[SessionSummary], dict[str, str] | None]


@dataclasses.dataclass(slots=True)
class RemoteList:
    path: pathlib.Path
    shown: HostSessions | None = None
    saved_at: float = -math.inf
    read: asyncio.Task[HostSessions] | None = None
    overdue: bool = False
    changed: bool = False
    appended: bool = False
    connected_read: bool = False
    received_at: float = -math.inf


@dataclasses.dataclass(slots=True)
class SessionsState:
    record_changed: typing.Callable[[str], None] | None = None
    host_connected: typing.Callable[[str], None] | None = None
    subscribers: set[NoticeQueue] = dataclasses.field(default_factory=set)
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)

    host_status: dict[str, str] = dataclasses.field(default_factory=dict)
    clients: dict[str, RemoteSessionClient] = dataclasses.field(default_factory=dict)
    rpc_timeouts: dict[tuple[str, str], tuple[float, int]] = dataclasses.field(default_factory=dict)
    read_diagnostics: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    tasks: list[asyncio.Task[None]] = dataclasses.field(default_factory=list)

    record_watch: session_watch.RecordWatch | None = None

    stop_requested: threading.Event = dataclasses.field(default_factory=threading.Event)

    record_index: session_watch.RecordSummaryIndex = dataclasses.field(default_factory=session_watch.RecordSummaryIndex)

    family_costs: _session_costs.FamilyCostCache = dataclasses.field(
        default_factory=lambda: _session_costs.FamilyCostCache(None)
    )

    slim_records: session_cost_slim.SlimRecordStore = dataclasses.field(
        default_factory=lambda: session_cost_slim.SlimRecordStore(None)
    )

    cost_warmer: _session_costs.FamilyCostWarmer | None = None

    local_list: _LocalListCache | None = None

    local_list_path: pathlib.Path | None = None
    saved_local_list: list[SessionSummary] | None = None
    local_list_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    appended_during_scan: set[str] = dataclasses.field(default_factory=set)
    local_scan_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    local_rescan_running: bool = False
    local_rescan_thread: threading.Thread | None = None
    local_rescan_stopping: bool = False

    local_rescan_flag_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)

    local_rescan_again: bool = False

    watch_loop: asyncio.AbstractEventLoop | None = None
    remote_lists: dict[str, RemoteList] = dataclasses.field(default_factory=dict)
    list_task: asyncio.Task[tuple[list[SessionSummary], list[dict[str, str]]]] | None = None
    list_reads: set[asyncio.Task[typing.Any]] = dataclasses.field(default_factory=set)
    detail_cache: collections.OrderedDict[tuple[str, pathlib.Path], tuple[tuple[int, bytes], dict[str, typing.Any]]] = (
        dataclasses.field(default_factory=collections.OrderedDict)
    )
    detail_cache_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)


class SessionNotFoundError(Exception):
    pass

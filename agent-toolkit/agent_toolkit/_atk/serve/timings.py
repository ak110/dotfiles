from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import datetime
import json
import logging
import math
import pathlib
import re
import threading
import time
import typing
import uuid

import quart
import werkzeug.datastructures

from agent_toolkit._atk import git_sync as _git_sync
from agent_toolkit._common import state_paths as _state_paths

logger = logging.getLogger(__name__)

MAX_LOG_BYTES = 1024 * 1024

REQUEST_ID_HEADER = "X-Atk-Request-Id"

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

_MAX_BROWSER_RECORDS = 200

_RECORDED_VIEWS = {"/api/entries": frozenset({"normal", "waiting"})}
"""軽い「判断待ち」と重い一覧が同じルートのため、分けないと所要を比べられない。 pyfltr: allow-comment(判断の理由)"""

_BROWSER_STRING_FIELDS = frozenset(
    {"page", "screen", "operation", "operation_id", "kind", "route", "request_id", "trigger", "outcome", "filename"}
)
_BROWSER_NUMBER_FIELDS = frozenset(
    {"fetch_ms", "render_ms", "total_ms", "queued_ms", "status", "notify_delay_ms", "published_at_ms", "started_at_ms"}
)
_BROWSER_FLAG_FIELDS = frozenset({"narrow"})
_MAX_STRING_LENGTH = 200

_UNRECORDED_PATHS = frozenset({"/api/events", "/api/review-records/events", "/api/sessions/events", "/api/timings"})


def default_log_path() -> pathlib.Path:
    return _state_paths.state_dir() / "serve" / "timings.jsonl"


class TimingLog:
    def __init__(self, path: pathlib.Path | None, *, max_bytes: int = MAX_LOG_BYTES) -> None:
        self.path = path
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._warned = False

    def write(self, record: dict[str, typing.Any]) -> None:
        if self.path is None:
            return
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(line.encode("utf-8")) > self._max_bytes:
                    self.path.replace(self.path.with_name(self.path.name + ".1"))
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(line)
            except OSError as error:
                if not self._warned:
                    logger.warning(
                        "所要の記録を書き込めません。原因を解消すると、次の操作から記録を再開します"
                        "（同じ失敗は再表示しない）: %s: %s",
                        self.path,
                        error,
                    )
                    self._warned = True


@dataclasses.dataclass
class RequestTiming:
    request_id: str
    started: float
    queue_ms: float = 0.0
    work_ms: float = 0.0
    lock_wait_ms: float = 0.0
    lock_hold_ms: float = 0.0

    def add_lock_wait(self, seconds: float) -> None:
        self.lock_wait_ms += seconds * 1000

    def add_lock_hold(self, seconds: float) -> None:
        self.lock_hold_ms += seconds * 1000


CURRENT: contextvars.ContextVar[RequestTiming | None] = contextvars.ContextVar("atk_serve_request_timing", default=None)
"""`asyncio.to_thread`はコンテキストをコピーして実行するため、実行枠のスレッドからも参照できる。
pyfltr: allow-comment(外部制約)
"""


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def _round(value: float) -> float:
    return round(value, 1)


def _page_fields(headers: werkzeug.datastructures.Headers) -> dict[str, typing.Any]:
    fields: dict[str, typing.Any] = {
        name: value
        for name, header in (("page", "X-Atk-Page"), ("screen", "X-Atk-Screen"))
        if _REQUEST_ID_RE.fullmatch(value := headers.get(header, ""))
    }
    if headers.get("X-Atk-Hidden-Screen") == "1":
        fields["hidden"] = True
    return fields


def _request_id(raw: str | None) -> str:
    if raw is not None and _REQUEST_ID_RE.fullmatch(raw):
        return raw
    return uuid.uuid4().hex[:16]


def register(app: quart.Quart, log: TimingLog) -> None:

    @app.before_request
    async def start_timing() -> None:
        path = quart.request.path
        if not path.startswith("/api/") or path in _UNRECORDED_PATHS:
            return
        timing = RequestTiming(_request_id(quart.request.headers.get(REQUEST_ID_HEADER)), time.perf_counter())
        quart.g.atk_timing = timing
        quart.g.atk_timing_token = CURRENT.set(timing)
        quart.g.atk_lock_token = _git_sync.LOCK_OBSERVER.set(timing)

    @app.after_request
    async def finish_timing(response: quart.Response) -> quart.Response:
        timing: RequestTiming | None = quart.g.get("atk_timing")
        if timing is None:
            return response
        response.headers[REQUEST_ID_HEADER] = timing.request_id
        view_args = quart.request.view_args or {}
        filename = view_args.get("filename") if isinstance(view_args.get("filename"), str) else None
        route = quart.request.url_rule.rule if quart.request.url_rule is not None else None
        view = quart.request.args.get("view")
        total_ms = (time.perf_counter() - timing.started) * 1000
        log.write(
            {
                "at": now_iso(),
                "source": "server",
                "kind": "request",
                "request_id": timing.request_id,
                "method": quart.request.method,
                "route": route,
                **_page_fields(quart.request.headers),
                **({"view": view} if view in _RECORDED_VIEWS.get(route or "", ()) else {}),
                "filename": filename,
                "status": response.status_code,
                "total_ms": _round(total_ms),
                "queue_ms": _round(timing.queue_ms),
                "work_ms": _round(timing.work_ms),
                "lock_wait_ms": _round(timing.lock_wait_ms),
                "lock_hold_ms": _round(timing.lock_hold_ms),
            }
        )
        return response

    @app.teardown_request
    async def reset_timing(_exception: BaseException | None) -> None:
        token = quart.g.pop("atk_timing_token", None)
        if token is not None:
            CURRENT.reset(token)
        lock_token = quart.g.pop("atk_lock_token", None)
        if lock_token is not None:
            _git_sync.LOCK_OBSERVER.reset(lock_token)

    @app.post("/api/timings")
    async def receive_timings() -> tuple[str, int]:
        data = await quart.request.get_json(silent=True)
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, list):
            return "", 400
        for record in records[:_MAX_BROWSER_RECORDS]:
            normalized = _browser_record(record)
            if normalized is not None:
                log.write({"at": now_iso(), "source": "browser", **normalized})
        return "", 204


def _browser_record(record: typing.Any) -> dict[str, typing.Any] | None:
    if not isinstance(record, dict):
        return None
    result: dict[str, typing.Any] = {}
    for key, value in record.items():
        if key in _BROWSER_STRING_FIELDS and isinstance(value, str):
            result[key] = value[:_MAX_STRING_LENGTH]
        elif key in _BROWSER_FLAG_FIELDS and isinstance(value, bool):
            result[key] = value
        elif (
            key in _BROWSER_NUMBER_FIELDS
            and isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            result[key] = _round(float(value))
    return result if result.get("operation") else None


def record_event(log: TimingLog, kind: str, **fields: typing.Any) -> None:
    log.write({"at": now_iso(), "source": "server", "kind": kind, **fields})


_STALL_CHECK_SECONDS = 1.0
_STALL_SECONDS = 3.0


async def record_stalls(log: TimingLog) -> None:
    """処理が数秒以上止まったことを残し、接続の空きを待った遅れと見分けられるようにする。

    `cpu_ms`が小さければ、処理の重さではなくホストの停止やディスクの待ちである。
    仮想マシンの停止中は単調時計が進まないことがあるため、時刻の差も見る。 pyfltr: allow-comment(外部制約)
    """
    while True:
        started, wall, cpu = time.monotonic(), time.time(), time.process_time()
        await asyncio.sleep(_STALL_CHECK_SECONDS)
        late = max(time.monotonic() - started, time.time() - wall) - _STALL_CHECK_SECONDS
        if late >= _STALL_SECONDS:
            record_event(log, "stall", total_ms=_round(late * 1000), cpu_ms=_round((time.process_time() - cpu) * 1000))

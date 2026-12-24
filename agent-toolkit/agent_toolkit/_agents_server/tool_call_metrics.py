from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import threading
import time
import typing
import uuid

from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import file_lock
lazy from agent_toolkit._agents_server import plugin_root

FILE_NAME = "agents-server-tool-calls.jsonl"
_MAX_BYTES = 32 * 1024 * 1024

# quota_exhaustedは全候補が利用枠で外れた`start`、fullは満員で断った`start`で、障害ではない。 pyfltr: allow-comment
type Result = typing.Literal[
    "success", "invalid_input", "authorization_denied", "cancelled", "waiting", "quota_exhausted", "full", "unexpected_error"
]
# 入力の不備を直す先（ツール名、引数名、必須項目、型）を選べるよう、エラー文に頼らず分類する。 pyfltr: allow-comment
type InputError = typing.Literal["unknown_tool", "missing_required", "type_mismatch", "other"]


class _Log:
    def __init__(self) -> None:
        self._dropped = 0
        self._counter_lock = threading.Lock()

    def append(self, path: pathlib.Path, row: dict[str, str | int | float]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(path.name + ".lock")
            with lock_path.open("a+", encoding="utf-8") as lock_file:
                file_lock.acquire_lock(lock_file, blocking=False)
                try:
                    self._write(path, row)
                finally:
                    file_lock.release_lock(lock_file)
        except Exception:  # noqa: BLE001  # 計測の書込失敗は欠落数に数え、本処理を止めない
            with self._counter_lock:
                self._dropped += 1

    def _write(self, path: pathlib.Path, row: dict[str, str | int | float]) -> None:
        # ファイルを書いている間に競合で捨てた行は、次の追記に残す。 pyfltr: allow-comment
        with self._counter_lock:
            dropped = self._dropped
        if dropped:
            row["dropped"] = dropped
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        file_lock.rotate_if_needed(path, _MAX_BYTES)
        with path.open("a", encoding="utf-8", newline="\n") as output:
            output.write(line)
        with self._counter_lock:
            self._dropped -= dropped


_LOG = _Log()


def _timestamp() -> str:
    return datetime.datetime.now().astimezone().isoformat()


@dataclasses.dataclass(frozen=True, slots=True)
class Call:
    path: pathlib.Path
    tool: str
    instance_id: str
    version: str
    call_id: str
    started_ns: int
    ignored_fields: int = 0

    @classmethod
    def start(cls, instance: logging_config.ServerInstance, tool: str, mode: str | None, ignored_fields: int = 0) -> Call:
        # 呼出元の環境で解決し直さず、管理サービスの起動時に確定した状態領域を使う。 pyfltr: allow-comment
        call = cls(
            instance.path.parent.parent / FILE_NAME,
            tool,
            instance.instance_id,
            plugin_root.SERVER_RUNTIME_CODE.version or "unknown",
            uuid.uuid4().hex,
            time.monotonic_ns(),
            ignored_fields,
        )
        row = call._row("start")
        if mode is not None:
            row["mode"] = mode
        _LOG.append(call.path, row)
        return call

    def _row(self, phase: str) -> dict[str, str | int | float]:
        return {
            "timestamp": _timestamp(),
            "phase": phase,
            "tool": self.tool,
            "version": self.version,
            "transport": "mcp",
            "instance_id": self.instance_id,
            "call_id": self.call_id,
        }

    def finish(self, result: Result, input_error: InputError | None = None, exception_type: str | None = None) -> None:
        elapsed_ms = (time.monotonic_ns() - self.started_ns) / 1_000_000
        row: dict[str, str | int | float] = {**self._row("end"), "elapsed_ms": elapsed_ms, "result": result}
        if input_error is not None:
            row["input_error"] = input_error
        if exception_type is not None:
            row["exception_type"] = exception_type
        if self.ignored_fields:
            # SDKは宣言外の引数を通知せずに捨てるため、名前と値は残さず件数だけを残す。 pyfltr: allow-comment
            row["ignored_fields"] = self.ignored_fields
        _LOG.append(self.path, row)

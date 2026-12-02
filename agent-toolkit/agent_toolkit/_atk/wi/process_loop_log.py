"""Claude Code agent-toolkit: `atk wi process-loop`実行時の観測ログモジュール。

目的は`process-loop`起動セッションのAWI件数・セッション全体の所要時間・
計画実行系サブエージェントの所要時間を後から分析できるよう機械記録することにある。

有効化条件は環境変数`AGENT_TOOLKIT_PROCESS_LOOP_SESSION=1`のセッションに限定し、
それ以外の対話セッションでは`append`を呼んでも何も書き込まない（no-op）。
本モジュールのimport自体は環境変数の値に関わらず副作用を持たない
（判定は`append`呼び出し時に行う）。

ログパスは状態ディレクトリ（`agent_toolkit._common.state_paths.state_dir`）配下の
`process-wi.log`とする。排他ロックとサイズローテーションは`_common/file_lock.py`へ委譲する。
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import time
import uuid
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import Literal

from filelock import FileLock

from agent_toolkit._common import message_format
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import locked_rotate_and_append as _locked_rotate_and_append
from agent_toolkit._common.process_loop_session import is_process_loop_session, rotation_handoff

_MAX_BYTES = 1_000_000
_ABORT_FILENAME = "process-wi-abort"
_INSTRUCTION_FILENAME = "process-wi-instructions"
_SOURCED_INSTRUCTION_FILENAME = "process-wi-instructions.v1"
INSTRUCTION_SEPARATOR = "\n---\n"
INSTRUCTION_MAX_CHARS = 2000

InstructionOrigin = Literal["user", "agent", "unknown"]


@dataclasses.dataclass(frozen=True)
class Instruction:
    body: str
    origin: InstructionOrigin = "unknown"
    session_id: str | None = None
    sender_action: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.body, str)
            or self.origin not in ("user", "agent", "unknown")
            or (self.session_id is not None and not isinstance(self.session_id, str))
            or (self.sender_action is not None and not isinstance(self.sender_action, str))
        ):
            raise ValueError("追加指示の本文か出所が不正")

    def source_label(self) -> str:
        if self.origin == "user":
            return "ユーザーの手入力"
        if self.origin == "agent":
            return f"エージェント（会話: {self.session_id or '不明'}、スキル・処理: {self.sender_action or '不明'}）"
        return "不明"

    def render(self) -> str:
        attributes = {"from": "agent-toolkit/process-loop", "origin": self.origin, "scope": "element body"}
        if self.origin == "user":
            return message_format.xml_message(
                message_format.FORWARDED_USER_INPUT_ELEMENT,
                self.body,
                {**attributes, "source": "atk wi process-loop instruct"},
            )
        if self.origin == "agent":
            attributes.update(
                {"sender-session": self.session_id or "unknown", "sender-action": self.sender_action or "unknown"}
            )
        return message_format.auto_message(self.body, source="process-loop", kind="instruction", attributes=attributes)


def log_path() -> Path:
    return _state_paths.state_dir() / "process-wi.log"


if __name__ == "__main__":
    print(log_path())


def abort_path() -> Path:
    return log_path().parent / _ABORT_FILENAME


def pending_rotation(session_id: str | None, environ: Mapping[str, str]) -> Path | None:
    handoff = rotation_handoff(session_id, environ)
    return handoff if handoff is not None and not abort_path().exists() else None


def instruction_path() -> Path:
    return log_path().parent / _INSTRUCTION_FILENAME


def sourced_instruction_path() -> Path:
    return instruction_path().with_name(_SOURCED_INSTRUCTION_FILENAME)


def _pending_instruction_path() -> Path:
    return instruction_path().with_suffix(".pending")


def _pending_delivered_path() -> Path:
    return _pending_instruction_path() / "delivered"


def has_instructions() -> bool:
    return (
        sourced_instruction_path().exists()
        or instruction_path().exists()
        or (_pending_instruction_path().exists() and not _pending_delivered_path().exists())
    )


def _read_legacy_instructions(path: Path) -> list[Instruction]:
    try:
        body = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [Instruction(item) for item in body.split(INSTRUCTION_SEPARATOR) if item]


def _read_sourced_instructions(path: Path) -> list[Instruction]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("追加指示の保持形式が不正")
    try:
        return [Instruction(**row) for row in rows]
    except TypeError as error:
        raise ValueError("追加指示の保持形式が不正") from error


def _read_instructions() -> list[Instruction]:
    pending = _pending_instruction_path()
    pending_instructions = not _pending_delivered_path().exists()
    legacy = [*(sorted(pending.glob("*.legacy")) if pending_instructions else []), instruction_path()]
    sourced = [*(sorted(pending.glob("*.v1")) if pending_instructions else []), sourced_instruction_path()]
    return [
        *(item for path in legacy for item in _read_legacy_instructions(path)),
        *(item for path in sourced for item in _read_sourced_instructions(path)),
    ]


def read_instructions() -> list[Instruction]:
    if not has_instructions():
        return []
    with FileLock(instruction_path().with_suffix(".lock"), timeout=10):
        return _read_instructions()


@contextlib.contextmanager
def _stage_instruction_consumption(*, launched_before_commit: bool = False) -> Generator[None]:
    pending = _pending_instruction_path()
    consumed = pending.with_suffix(f".consumed-{uuid.uuid4().hex}")
    if _pending_delivered_path().exists():
        pending.replace(consumed)
        shutil.rmtree(consumed, ignore_errors=True)
    pending.mkdir(exist_ok=True)
    for kind, path in (("legacy", instruction_path()), ("v1", sourced_instruction_path())):
        index = len(list(pending.glob(f"*.{kind}")))
        with contextlib.suppress(FileNotFoundError):
            path.replace(pending / f"{index:06}.{kind}")
    yield
    try:
        pending.replace(consumed)
    except OSError:
        if not launched_before_commit:
            raise
        atomic_write(_pending_delivered_path(), "")
    else:
        shutil.rmtree(consumed, ignore_errors=True)


def append_instruction(
    body: str,
    *,
    origin: InstructionOrigin = "unknown",
    session_id: str | None = None,
    sender_action: str | None = None,
) -> tuple[bool, str]:
    path = instruction_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=10):
        text = body.strip()
        if not text:
            return False, "本文が空である"
        instruction = Instruction(text, origin, session_id, sender_action)
        existing = _read_instructions()
        if instruction in existing:
            return False, "同じ本文と出所の追加指示が保持済みである"
        merged = [*existing, instruction]
        total = len(INSTRUCTION_SEPARATOR.join(item.body for item in merged))
        if total > INSTRUCTION_MAX_CHARS:
            return False, f"保持中の合計が上限{INSTRUCTION_MAX_CHARS}文字を超える（投入後{total}文字）"
        rows = [dataclasses.asdict(item) for item in [*_read_sourced_instructions(sourced_instruction_path()), instruction]]
        atomic_write(sourced_instruction_path(), json.dumps(rows, ensure_ascii=False))
        return True, f"保持中の追加指示は{len(merged)}件である"


def discard_instructions() -> int:
    path = instruction_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=10):
        count = len(_read_instructions())
        if count:
            with _stage_instruction_consumption():
                pass
        return count


@contextlib.contextmanager
def launch_instructions(*, timeout: float = 10, starting_process: bool = False) -> Generator[str]:
    path = instruction_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path.with_suffix(".lock"), timeout=timeout):
        instructions = _read_instructions()
        if not instructions:
            yield ""
        else:
            with _stage_instruction_consumption(launched_before_commit=starting_process):
                yield "\n\n".join(item.render() for item in instructions)


def recent_session_ids() -> tuple[tuple[str, str], ...]:
    """終了済みの会話を、同じIDを除き新しい記録から最大5件返す。  pyfltr: allow-comment"""
    path = log_path()
    found: dict[str, str] = {}
    for candidate in (path, path.with_suffix(".log.1")):
        try:
            lines = candidate.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        for line in reversed(lines):
            parts = line.split()
            if len(parts) < 3 or parts[1] != "event=session_end":
                continue
            for field in parts[2:]:
                if field.startswith("session_id=") and (identifier := field.removeprefix("session_id=")):
                    found.setdefault(identifier, parts[0])
                    if len(found) == 5:
                        return tuple(found.items())
                    break
    return tuple(found.items())


def append(event: str, *, session_id: str | None = None, **fields: object) -> None:
    """観測イベントを1行追記する。

    `AGENT_TOOLKIT_PROCESS_LOOP_SESSION=1`未設定のセッションではno-opとする。
    出力形式: `<ISO8601> event=<name> k=v k=v ...`。
    書き込み失敗（権限不足等）は呼び出し元の動作へ影響させないため無視する。
    """
    if not is_process_loop_session(session_id, os.environ):
        return
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    if session_id is not None:
        fields = {"session_id": session_id, **fields}
    rendered = " ".join(f"{key}={value}" for key, value in fields.items())
    line = f"{timestamp} event={event}" + (f" {rendered}" if rendered else "") + "\n"
    _locked_rotate_and_append(log_path(), line, _MAX_BYTES)

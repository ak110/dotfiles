"""被験の`claude -p`か`codex exec`を、最終の返答が記録に出るまで動かす。

`claude -p`は、`run_in_background`で始めた終わらない処理（サーバーなど）が残ると、返答の後も終わらない。
待ち続けると試行が時間切れになり、終えた課題の結果を失う。 pyfltr: allow-comment(外部制約)
"""

from __future__ import annotations

import json
import pathlib
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from agent_toolkit._common import agents_db, delegated_session, inherited_venv, mcp_environment, process_tree
from agent_toolkit._common.json_lines import split_lines

LINGER_SECONDS = 120.0
"""背景の試験などの終わりを受けて被験が続きを始められるよう、返答の後もこの間は待つ。
pyfltr: allow-comment(判断の理由)
"""
_POLL_SECONDS = 1.0
BACKGROUND_STOPPED = "harness.background_stopped"


def environment(base: Mapping[str, str]) -> dict[str, str]:
    result = dict(base)
    inherited_venv.strip_inherited_venv(result)
    mcp_environment.strip_conversation_context(result)
    for name in (*agents_db.RUNNER_ENV_NAMES, delegated_session.HANDOFF_PATH_ENV):
        result.pop(name, None)
    return result


def _sizes(record: pathlib.Path) -> dict[pathlib.Path, int]:
    files = record.glob("*/*.jsonl") if record.is_dir() else [record] if record.exists() else []
    return {path: path.stat().st_size for path in files}


def _exit_code_after_reply(text: str) -> int | None:
    """背景の処理の終わりを受けた被験は、最初の`assistant`の行より先に、通知か`init`か`enqueue`の行を出して続きを始める。
    サーバーだけが残る間は、これらの行は出ない（Claude Code 2.1.358で確認）。 pyfltr: allow-comment(外部制約)
    """
    code: int | None = None
    for line in split_lines(text):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        match entry:
            case {"type": "result"}:
                code = int(bool(entry.get("is_error")))
            case {"type": "assistant", "isApiErrorMessage": True}:
                code = 1
            case {"type": "assistant", "message": {"stop_reason": "end_turn" | "stop_sequence"}}:
                code = 0
            case {"type": "attachment", "attachment": {"type": "max_turns_reached"}}:
                code = 1
            case (
                {"type": "assistant" | "user"}
                | {"type": "system", "subtype": "task_notification" | "init"}
                | {"type": "queue-operation", "operation": "enqueue"}
            ):
                code = None
    return code


def find_reply(record: pathlib.Path, start: Mapping[pathlib.Path, int]) -> int | None:
    codes = []
    for path in _sizes(record):
        with path.open("rb") as file:
            file.seek(start.get(path, 0))
            text = file.read().decode("utf-8", errors="replace")
        if (code := _exit_code_after_reply(text)) is not None:
            codes.append(code)
    return max(codes, default=None)


class _Watcher:
    def __init__(self, record: pathlib.Path, linger: float) -> None:
        self._record = record
        self._linger = linger
        self._start = _sizes(record)
        self.ended = threading.Event()
        self.stop = threading.Event()
        self.exit_code = 0

    def watch(self) -> None:
        sizes, changed = self._start, time.monotonic()
        while not self.ended.wait(min(_POLL_SECONDS, self._linger)):
            current = _sizes(self._record)
            if current != sizes:
                sizes, changed = current, time.monotonic()
            elif time.monotonic() - changed >= self._linger:
                changed = time.monotonic()
                if (code := find_reply(self._record, self._start)) is not None:
                    self.exit_code = code
                    self.stop.set()
                    return


class Outcome(NamedTuple):
    exit_code: int
    background_stopped: bool = False


def run(command: Sequence[str], record: pathlib.Path, *, linger: float | None = None, **kwargs: Any) -> Outcome:
    """`record`は、標準出力を追記するファイルか、Claude Codeの会話の記録を置く`projects`のディレクトリ。
    `claude`は結果の出力をSIGTERMを受けるまで遅らせることがあるため、残った処理ごと止める時も強制終了を先にしない。
    pyfltr: allow-comment(外部制約)
    """
    watcher = _Watcher(record, LINGER_SECONDS if linger is None else linger)
    thread = threading.Thread(target=watcher.watch, daemon=True)
    thread.start()
    try:
        return Outcome(process_tree.run_with_timeout(command, check=False, cancelled=watcher.stop, **kwargs).returncode)
    except process_tree.ProcessCancelled:
        print("最終の返答の後に残った背景の処理を止めて、試行を終える", file=sys.stderr)
        if record.is_file():
            with record.open("a", encoding="utf-8") as file:
                file.write(json.dumps({"type": BACKGROUND_STOPPED}) + "\n")
        return Outcome(watcher.exit_code, background_stopped=True)
    finally:
        watcher.ended.set()
        thread.join()

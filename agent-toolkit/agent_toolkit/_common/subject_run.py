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
from collections.abc import Sequence
from typing import Any

from agent_toolkit._common import process_tree
from agent_toolkit._common.json_lines import split_lines

LINGER_SECONDS = 120.0
"""背景の試験などの終わりを受けて被験が続きを始められるよう、返答の後もこの間は待つ。
pyfltr: allow-comment(判断の理由)
"""
_POLL_SECONDS = 1.0


def _has_replied(record: pathlib.Path, start: int) -> bool:
    with record.open("rb") as file:
        file.seek(start)
        text = file.read().decode("utf-8", errors="replace")
    replied = False
    for line in split_lines(text):
        try:
            kind = json.loads(line).get("type")
        except ValueError, AttributeError:
            continue
        if kind in ("assistant", "user", "result"):
            replied = kind == "result"
    return replied


def _watch(record: pathlib.Path, start: int, linger: float, ended: threading.Event, stop: threading.Event) -> None:
    size, changed = start, time.monotonic()
    while not ended.wait(min(_POLL_SECONDS, linger)):
        current = record.stat().st_size
        if current != size:
            size, changed = current, time.monotonic()
        elif time.monotonic() - changed >= linger:
            if _has_replied(record, start):
                stop.set()
                return
            changed = time.monotonic()


def run(command: Sequence[str], record: pathlib.Path, *, linger: float = LINGER_SECONDS, **kwargs: Any) -> int:
    ended, stop = threading.Event(), threading.Event()
    watcher = threading.Thread(target=_watch, args=(record, record.stat().st_size, linger, ended, stop), daemon=True)
    watcher.start()
    try:
        return process_tree.run_with_timeout(command, check=False, cancelled=stop, **kwargs).returncode
    except process_tree.ProcessCancelled:
        print("最終の返答の後に残った背景の処理を止めて、試行を終える", file=sys.stderr)
        return 0
    finally:
        ended.set()
        watcher.join()

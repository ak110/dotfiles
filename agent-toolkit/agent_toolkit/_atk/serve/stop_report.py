"""systemdは停止の上限（`TimeoutStopSec`、10秒）でSIGKILLを送り、その後は何を待っていたかを調べられない。
pyfltr: allow-comment(外部制約)
"""

import asyncio
import contextlib
import logging
import shlex
import sys
import threading
import traceback

import psutil

from agent_toolkit._common.diagnostic_redaction import redact_secrets

REPORT_SECONDS = 7.0
"""停止要求から記録までの時間。2026-12-24のeuryaleの正常な停止は最長5秒だった。 pyfltr: allow-comment(判断の理由)"""

_COMMAND_CHARS = 300

_logger = logging.getLogger(__name__)


def arm(loop: asyncio.AbstractEventLoop) -> None:
    timer = threading.Timer(REPORT_SECONDS, _report, (loop,))
    timer.name = "atk-serve-stop-report"
    timer.daemon = True
    timer.start()


def _report(loop: asyncio.AbstractEventLoop) -> None:
    _logger.warning(
        "停止要求から%.0f秒たっても終わらないため、残る処理を記録します\n%s",
        REPORT_SECONDS,
        redact_secrets("\n".join((*_children(), *_threads(), *_tasks(loop)))),
    )


def _command(argv: list[str]) -> str:
    text = shlex.join(argv)
    # 配布ルートなど長い引数が前に並ぶため、何をしていたかを示す末尾を残す。 pyfltr: allow-comment(判断の理由)
    return text if len(text) <= _COMMAND_CHARS else f"…{text[-_COMMAND_CHARS:]}"


def _children() -> list[str]:
    lines = []
    for child in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.Error):
            lines.append(f"子プロセス {child.pid}: {_command(child.cmdline())}")
    return lines


def _threads() -> list[str]:
    frames = sys._current_frames()
    lines = []
    for thread in threading.enumerate():
        if thread is threading.current_thread() or (frame := frames.get(thread.ident or 0)) is None:
            continue
        kind = "（終了を待たない）" if thread.daemon else ""
        lines.append(f"スレッド {thread.name}{kind}\n{''.join(traceback.format_stack(frame)).rstrip()}")
    return lines


def _tasks(loop: asyncio.AbstractEventLoop) -> list[str]:
    """別のスレッドから読むため、読む途中で終わったタスクは読めないことがある。 pyfltr: allow-comment(判断の理由)"""
    lines = []
    for task in asyncio.all_tasks(loop):
        try:
            lines.append(f"タスク {task.get_name()}\n{asyncio.format_call_graph(task)}")
        except (RuntimeError, AttributeError) as error:
            lines.append(f"タスク {task.get_name()}: 読めません: {error}")
    return lines

"""2026年12月23日の負荷30（8CPU）では、CPUを4秒使う`wi-stage-costs`が、下げないと22〜25秒、下げると58〜120秒かかった。
そのため、CPUを`GRACE_CPU_SECONDS`使うまでは下げない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import atexit
import contextlib
import os
import pathlib
import signal
import sys
import types
lazy import multiprocessing
lazy import threading

NICENESS = 10
DELEGATE_NICENESS = 5
GRACE_CPU_SECONDS = 60.0
_CHECK_INTERVAL_SECONDS = 1.0
_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def lower_after_grace() -> None:
    """仕事をスレッドやgitの子に任せる集計もあるため、CPU時間だけを数えるタイマー（`ITIMER_PROF`）は使わず、子を含むCPU
    時間を定期に読む。 pyfltr: allow-comment(判断の理由)
    """
    if not hasattr(os, "setpriority"):
        return

    def check(_signum: int, _frame: types.FrameType | None) -> None:
        if sum(os.times()[:4]) >= GRACE_CPU_SECONDS:
            signal.setitimer(signal.ITIMER_REAL, 0)
            lower()

    signal.signal(signal.SIGALRM, check)
    # 終了処理はハンドラーを既定へ戻すので、残ったタイマーの合図が届くと、成功した集計がシグナルで終わる。
    # pyfltr: allow-comment(外部制約)
    atexit.register(signal.setitimer, signal.ITIMER_REAL, 0)
    signal.setitimer(signal.ITIMER_REAL, _CHECK_INTERVAL_SECONDS, _CHECK_INTERVAL_SECONDS)


def start_pool_worker() -> None:
    """親だけがTERMやKILLで終わると、プールの子は次の仕事を待ったまま残る。 pyfltr: allow-comment(外部制約)"""
    lower_after_grace()
    threading.Thread(target=_exit_with_parent, daemon=True).start()


def _exit_with_parent() -> None:
    if (parent := multiprocessing.parent_process()) is not None:
        parent.join()
        os._exit(1)


def lower() -> None:
    """Linuxの`setpriority`は1つのスレッドにだけ働く。
    後から作るスレッドと子は、作ったスレッドの値を引き継ぐ。 pyfltr: allow-comment(外部制約)
    """
    tasks = pathlib.Path("/proc/self/task")
    for thread in [int(path.name) for path in tasks.iterdir()] if tasks.is_dir() else [0]:
        with contextlib.suppress(ProcessLookupError):
            if os.getpriority(os.PRIO_PROCESS, thread) < NICENESS:
                os.setpriority(os.PRIO_PROCESS, thread, NICENESS)


def lower_delegate(pid: int) -> None:
    if hasattr(os, "setpriority"):
        with contextlib.suppress(OSError):
            if os.getpriority(os.PRIO_PROCESS, pid) < DELEGATE_NICENESS:
                os.setpriority(os.PRIO_PROCESS, pid, DELEGATE_NICENESS)


def lower_for_direct_run(script: str) -> None:
    if (entry := _interpreter_script()) is not None and pathlib.Path(entry).resolve() == pathlib.Path(script).resolve():
        lower_after_grace()


def _interpreter_script() -> str | None:
    arguments = iter(sys.orig_argv[1:])
    for argument in arguments:
        if argument in _VALUE_OPTIONS:
            next(arguments, None)
        elif argument in {"-c", "-m"}:
            return None
        elif not argument.startswith("-"):
            return argument
    return None

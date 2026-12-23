"""長く動く分析・計測と、委譲先の担当のプロセスの優先度を下げる。  pyfltr: allow-comment

分析・計測は検証より後に、担当とその子（試験など）はユーザーの操作と`atk serve`より後にCPUを使わせる。

2026年12月7日に`wi-stage-costs`が0.56CPUを40分以上使い、12月8日には担当が`cost_metrics.py`の変更前後の2本を
仮想環境のPythonで直接起動し、各90%のCPUを使った。`atk run-script`の経路だけで下げると、直接の起動では下がらない。

最初から下げると、短い集計まで混んだホストで待つ。2026年12月23日の負荷30（8CPU）では、CPUを4秒使う`wi-stage-costs`が、
下げないと22〜25秒、下げると58〜120秒かかった。そのため、CPUを`GRACE_CPU_SECONDS`使うまでは下げない。
"""

from __future__ import annotations

import atexit
import contextlib
import os
import pathlib
import signal
import sys
import types

NICENESS = 10
DELEGATE_NICENESS = 5
"""担当の優先度。分析・計測（`NICENESS`）よりは先に動かす。  pyfltr: allow-comment"""
# 普段の集計（CPUで数秒）が終わり、長く動く集計だけが対象になる長さ。  pyfltr: allow-comment
GRACE_CPU_SECONDS = 60.0
_CHECK_INTERVAL_SECONDS = 1.0
_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def lower_after_grace() -> None:
    """このプロセスと終わった子がCPUを合計`GRACE_CPU_SECONDS`使った時に優先度を下げる。  pyfltr: allow-comment

    仕事をスレッドやgitの子に任せる集計もあるため、CPU時間だけを数えるタイマー（`ITIMER_PROF`）は使わず、
    子を含むCPU時間を定期に読む。タイマーは子へ引き継がれないので、並列に処理する子は自分で呼ぶ。
    """
    if not hasattr(os, "setpriority"):
        return

    def check(_signum: int, _frame: types.FrameType | None) -> None:
        if sum(os.times()[:4]) >= GRACE_CPU_SECONDS:
            signal.setitimer(signal.ITIMER_REAL, 0)
            lower()

    signal.signal(signal.SIGALRM, check)
    # 終了処理はハンドラーを既定へ戻すので、残ったタイマーの合図は、成功した集計をシグナルで終わらせる。  pyfltr: allow-comment
    atexit.register(signal.setitimer, signal.ITIMER_REAL, 0)
    signal.setitimer(signal.ITIMER_REAL, _CHECK_INTERVAL_SECONDS, _CHECK_INTERVAL_SECONDS)


def lower() -> None:
    """全スレッドの優先度を絶対値で下げる。同じプロセスで複数回呼ばれても累積しない。  pyfltr: allow-comment

    Linuxの`setpriority`は1つのスレッドにだけ働く。後から作るスレッドと子は、作ったスレッドの値を引き継ぐ。
    """
    tasks = pathlib.Path("/proc/self/task")
    for thread in [int(path.name) for path in tasks.iterdir()] if tasks.is_dir() else [0]:
        # 列挙の後に終わったスレッドは対象にしない。  pyfltr: allow-comment
        with contextlib.suppress(ProcessLookupError):
            if os.getpriority(os.PRIO_PROCESS, thread) < NICENESS:
                os.setpriority(os.PRIO_PROCESS, thread, NICENESS)


def lower_delegate(pid: int) -> None:
    """起動した直後の担当のプロセスを下げる。後から起動する子も引き継ぐ。  pyfltr: allow-comment

    既に低いか、終わったプロセスは変えない。優先度を変えられなくても、担当は動かす。
    """
    if hasattr(os, "setpriority"):
        with contextlib.suppress(OSError):
            if os.getpriority(os.PRIO_PROCESS, pid) < DELEGATE_NICENESS:
                os.setpriority(os.PRIO_PROCESS, pid, DELEGATE_NICENESS)


def lower_for_direct_run(script: str) -> None:
    """インタープリターが`script`を直接起動したときだけ、長く動けば下がるようにする。  pyfltr: allow-comment

    優先度は非特権では戻せないため、`atk run-script`や試験のworkerなど他の処理と同じプロセスで動くときは変えない。
    """
    if (entry := _interpreter_script()) is not None and pathlib.Path(entry).resolve() == pathlib.Path(script).resolve():
        lower_after_grace()


def _interpreter_script() -> str | None:
    """インタープリターが実行するスクリプトのパスを返す。`-c`・`-m`の起動では`None`。  pyfltr: allow-comment"""
    arguments = iter(sys.orig_argv[1:])
    for argument in arguments:
        if argument in _VALUE_OPTIONS:
            next(arguments, None)
        elif argument in {"-c", "-m"}:
            return None
        elif not argument.startswith("-"):
            return argument
    return None

"""長く動く分析・計測のプロセスの優先度を下げ、検証とCPUを奪い合わないようにする。  pyfltr: allow-comment

2026年12月7日に`wi-stage-costs`が0.56CPUを40分以上使い、12月8日には担当が`cost_metrics.py`の変更前後の2本を
仮想環境のPythonで直接起動し、各90%のCPUを使った。`atk run-script`の経路だけで下げると、直接の起動では下がらない。

最初から下げると、短い集計まで混んだホストで待つ。2026年12月23日の負荷30（8CPU）では、CPUを4秒使う`wi-stage-costs`が、
下げないと22〜25秒、下げると58〜120秒かかった。そのため、CPUを`GRACE_CPU_SECONDS`使うまでは下げない。
"""

from __future__ import annotations

import os
import pathlib
import signal
import sys
import threading

NICENESS = 10
# 普段の集計（CPUで数秒）が終わり、長く動く集計だけが対象になる長さ。  pyfltr: allow-comment
GRACE_CPU_SECONDS = 60.0
_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def lower_after_grace() -> None:
    """このプロセスがCPUを`GRACE_CPU_SECONDS`使った時に優先度を下げる。  pyfltr: allow-comment

    タイマーは子プロセスへ引き継がれないため、並列に処理する子は自分で呼ぶ。
    タイマーを使えない環境（メインスレッド以外など）では、すぐに下げる。
    """
    if not hasattr(os, "setpriority"):
        return
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        lower()
        return
    signal.signal(signal.SIGPROF, lambda _signum, _frame: lower())
    signal.setitimer(signal.ITIMER_PROF, GRACE_CPU_SECONDS)


def lower() -> None:
    """同じプロセスで複数回呼ばれても累積しないよう、絶対値で1回だけ下げる。  pyfltr: allow-comment"""
    if hasattr(os, "setpriority") and os.getpriority(os.PRIO_PROCESS, 0) < NICENESS:
        os.setpriority(os.PRIO_PROCESS, 0, NICENESS)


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

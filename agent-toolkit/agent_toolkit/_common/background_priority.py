"""長く動く分析・計測と、委譲先の担当のプロセスの優先度を下げる。  pyfltr: allow-comment

分析・計測は検証より後に、担当とその子（試験など）はユーザーの操作と`atk serve`より後にCPUを使わせる。

2026年12月7日に`wi-stage-costs`が0.56CPUを40分以上使い、12月8日には担当が`cost_metrics.py`の変更前後の2本を
仮想環境のPythonで直接起動し、各90%のCPUを使った。`atk run-script`の経路だけで下げると、直接の起動では下がらない。
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import sys

NICENESS = 10
DELEGATE_NICENESS = 5
"""担当の優先度。分析・計測（`NICENESS`）よりは先に動かす。  pyfltr: allow-comment"""
_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def lower() -> None:
    """同じプロセスで複数回呼ばれても累積しないよう、絶対値で1回だけ下げる。  pyfltr: allow-comment"""
    if hasattr(os, "setpriority") and os.getpriority(os.PRIO_PROCESS, 0) < NICENESS:
        os.setpriority(os.PRIO_PROCESS, 0, NICENESS)


def lower_delegate(pid: int) -> None:
    """起動した直後の担当のプロセスを下げる。後から起動する子も引き継ぐ。  pyfltr: allow-comment

    既に低いか、終わったプロセスは変えない。優先度を変えられなくても、担当は動かす。
    """
    if hasattr(os, "setpriority"):
        with contextlib.suppress(OSError):
            if os.getpriority(os.PRIO_PROCESS, pid) < DELEGATE_NICENESS:
                os.setpriority(os.PRIO_PROCESS, pid, DELEGATE_NICENESS)


def lower_for_direct_run(script: str) -> None:
    """インタープリターが`script`を直接起動したときだけ下げる。  pyfltr: allow-comment

    優先度は非特権では戻せないため、`atk run-script`や試験のworkerなど他の処理と同じプロセスで動くときは変えない。
    """
    if (entry := _interpreter_script()) is not None and pathlib.Path(entry).resolve() == pathlib.Path(script).resolve():
        lower()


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

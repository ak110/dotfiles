"""旧統括（S7で撤去した対話CLIの統括）が動いているかの検出。  pyfltr: allow-comment

旧統括を動かしたまま配布物を更新すると、新版の中断は旧統括へ届かず、新版を起動すると旧統括と同じ対象を並行して扱う。
新版の`run`は、旧統括の会話（旧統括が子の会話へ渡した環境の印を持つプロセス）が残る間は起動しない。
旧方式の中断の互換は作らない。旧統括の会話が全て終わった環境では不要になる処理である。
"""

from __future__ import annotations

import os

import psutil

SESSION_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID"
"""旧統括が自分の会話へ渡した印。新版は立てない。update-dotfilesが立てる印とは別。  pyfltr: allow-comment"""


def running() -> list[int]:
    """旧統括の会話のプロセスのうち、親が同じ印を持たないもの（会話の起点）のPID。  pyfltr: allow-comment"""
    marked: dict[int, int | None] = {}
    for process in psutil.process_iter():
        if process.pid == os.getpid():
            continue
        try:
            if process.environ().get(SESSION_ENV):
                marked[process.pid] = process.ppid()
        except psutil.Error, OSError:
            continue
    return sorted(pid for pid, parent in marked.items() if parent not in marked)

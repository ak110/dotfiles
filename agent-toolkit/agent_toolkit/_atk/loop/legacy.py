"""旧統括（S7で撤去した対話CLIの統括）が動いているかの検出。  pyfltr: allow-comment

旧統括を動かしたまま配布物を更新すると、新版の中断は旧統括へ届かず、新版を起動すると旧統括と同じ対象を並行して扱う。
新版の`run`は、旧統括の本体（引数なしの`atk wi process-loop`の監視プロセス）と、旧統括が起動した会話
（環境の印を持つプロセス）が残る間は起動しない。
旧方式の中断の互換は作らない。旧統括が全ての環境で終わったら、この検出ごと消す。
"""

from __future__ import annotations

import os

import psutil

SESSION_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID"
"""旧統括が会話へ渡した会話IDの印。新版は立てない。update-dotfilesが立てる印とは別。  pyfltr: allow-comment"""
CLAIM_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM"
"""旧統括が会話の起動前に渡した印。会話IDを後から知るCodex・agyの会話もこちらは持つ。  pyfltr: allow-comment"""
_CURRENT = frozenset({"run", "status", "abort", "abort-cancel", "decision-submit", "-h", "--help"})


def is_body(argv: list[str]) -> bool:
    """新版に無い起動（引数なし・旧オプション）の`atk wi process-loop`を旧統括の本体とみなす。  pyfltr: allow-comment"""
    for index in range(len(argv) - 1):
        if argv[index] == "wi" and argv[index + 1] == "process-loop":
            rest = argv[index + 2 :]
            return not rest or (rest[0].startswith("-") and rest[0] not in _CURRENT)
    return False


def running() -> tuple[list[int], list[int]]:
    """旧統括の本体のPIDと、旧統括の会話のプロセスのうち親が同じ印を持たないもの（会話の起点）のPID。  pyfltr: allow-comment"""
    bodies: list[int] = []
    marked: dict[int, int | None] = {}
    for process in psutil.process_iter():
        if process.pid == os.getpid():
            continue
        try:
            if is_body(process.cmdline()):
                bodies.append(process.pid)
                continue
            environ = process.environ()
            if environ.get(SESSION_ENV) or environ.get(CLAIM_ENV):
                marked[process.pid] = process.ppid()
        except psutil.Error, OSError:
            continue
    return sorted(bodies), sorted(pid for pid, parent in marked.items() if parent not in marked and parent not in bodies)

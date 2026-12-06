"""担当の会話のturnの終了を、w2の待機記録から読み位置つきで取り込むための部品。  pyfltr: allow-comment

監督は担当がいる間`atk agents wait`を子として動かし続け、案内された終了を待機記録から読む。
読み位置（`cursor.json`）は配送の後に進めるので、途中で落ちても同じ行を読み直す。
agents_serverの状態は統括を起こすきっかけで、完了の根拠にはしない（完了はレーンの報告とGitの事実で判定する）。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import time
from collections.abc import Callable

from agent_toolkit._atk.loop import children
from agent_toolkit._common import process_tree

_RETRY_SECONDS = 30.0
UNKNOWN = "unknown session"
# 担当がもう動かない状態。Noneはagents_serverが会話を知らない（消えた）ことを表す。  # pyfltr: allow-comment
ENDED: frozenset[str | None] = frozenset({"completed", "interrupted", "failed", None})


class Waiter:
    """担当がいる間だけ`atk agents wait`を動かす。終了したら待機記録に新しい行がありうる。  pyfltr: allow-comment"""

    def __init__(self, log: pathlib.Path, environment: Callable[[str], dict[str, str]] = children.environment) -> None:
        self.log = log
        self.environment = environment
        self.process: subprocess.Popen[bytes] | None = None
        self.not_before = 0.0
        self.caller: str | None = None

    def poll(self, session_id: str, wanted: bool) -> bool:
        if self.process is not None and self.process.poll() is None and self.caller != session_id:
            # 呼出元（統括）が交代したら、前任を呼出元にした待機を止めて後任で待ち直す。  # pyfltr: allow-comment
            self.close()
            self.not_before = 0.0
        if self.process is not None and self.process.poll() is None:
            return False
        finished = self.process is not None
        if finished and self.process is not None and self.process.returncode not in (0, 3):
            self.not_before = time.time() + _RETRY_SECONDS
        self.process = None
        if wanted and time.time() >= self.not_before:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            self.caller = session_id
            with self.log.open("wb") as stream:
                self.process = subprocess.Popen(
                    children.argv(["agents", "wait"]),
                    env=self.environment(session_id),
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
        return finished

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            process_tree.stop_owned_process(self.process, context="atk agents waitの子")


def read_cursor(path: pathlib.Path) -> int:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("seq", 0)
    except OSError, ValueError, AttributeError:
        return 0
    return value if isinstance(value, int) else 0


def status(session_id: str, scheduler_id: str) -> str | None:
    """担当の会話の状態を返す。agents_serverが会話を知らなければNone、照会できなければ例外にする。  pyfltr: allow-comment"""
    result = children.atk(["agents", "show", session_id], session_id=scheduler_id, timeout=60)
    if result.returncode == 0:
        value = children.json_output(result).get("status")
        return str(value) if value is not None else ""
    if UNKNOWN in result.stdout + result.stderr:
        return None
    raise ValueError(f"担当の状態を照会できない: {children.tail(result, 300)}")

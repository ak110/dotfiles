"""担当とオーケストレーターのturnの終了をagents_serverの待機記録へ案内させる`atk agents wait`の子。  pyfltr: allow-comment

スーパーバイザーはオーケストレーターがいる間`atk agents wait`を子として動かし続け、
案内された終了を待機記録から読む（読み位置はスーパーバイザーの`state.json`）。
agents_serverの状態はオーケストレーターを起こすきっかけで、完了の根拠にはしない（完了はレーンの報告とGitの事実で判定する）。
"""

from __future__ import annotations

import pathlib
import subprocess
import time

from agent_toolkit._atk.loop import children
from agent_toolkit._common import process_tree

_RETRY_SECONDS = 30.0
UNKNOWN = "unknown session"


class Waiter:
    """担当がいる間だけ`atk agents wait`を動かす。終了したら待機記録に新しい行がありうる。  pyfltr: allow-comment"""

    def __init__(self, log: pathlib.Path) -> None:
        self.log = log
        self.process: subprocess.Popen[bytes] | None = None
        self.not_before = 0.0

    def poll(self, session_id: str, wanted: bool) -> bool:
        if self.process is not None and self.process.poll() is None:
            return False
        finished = self.process is not None
        if finished and self.process is not None and self.process.returncode not in (0, 3):
            self.not_before = time.time() + _RETRY_SECONDS
        self.process = None
        if wanted and time.time() >= self.not_before:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with self.log.open("wb") as stream:
                self.process = subprocess.Popen(
                    children.argv(["agents", "wait"]),
                    env=children.environment(session_id),
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                )
        return finished

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            process_tree.stop_owned_process(self.process, context="atk agents waitの子")

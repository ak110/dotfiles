"""担当の会話のturnの終了を、w2の待機記録から読み位置つきで取り込む。  pyfltr: allow-comment

スケジューラーは担当がいる間`atk agents wait`を子として動かし続け、案内された終了を待機記録から読む。
読み位置（`cursor.json`）はイベントを追記した後に進めるので、途中で落ちても同じ行を読み直し、冪等キーで重複を捨てる。
agents_serverの状態は周期を起こすきっかけで、相を進める根拠にはしない（相はレーンの報告とGitの事実で進む）。
"""

from __future__ import annotations

import datetime
import json
import pathlib
import subprocess
import time
from collections.abc import Iterator

from agent_toolkit._agents_server import wait_journal
from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop import model as m

_WRITER = "root.json"
_RETRY_SECONDS = 30.0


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
            self.process.terminate()


def read_cursor(path: pathlib.Path) -> int:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("seq", 0)
    except OSError, ValueError, AttributeError:
        return 0
    return value if isinstance(value, int) else 0


def ended(state: m.LoopState, cursor: int) -> tuple[list[tuple[str, m.LaneSessionEnded]], int]:
    """読み位置より後の終了の行を、担当のいるレーンの`LaneSessionEnded`にする。  pyfltr: allow-comment"""
    lanes = {lane.session_id: lane.lane_id for lane in state.lanes.values() if lane.session_id}
    events: list[tuple[str, m.LaneSessionEnded]] = []
    latest = cursor
    for entry in wait_journal.entries(wait_journal.journal_path(state.scheduler_id, _WRITER)):
        seq = entry.get("seq")
        if not isinstance(seq, int) or seq <= cursor:
            continue
        latest = max(latest, seq)
        events.extend(_ends(entry, lanes))
    return events, latest


def _ends(entry: dict, lanes: dict[str, str]) -> Iterator[tuple[str, m.LaneSessionEnded]]:
    row = entry.get("row")
    status = row.get("status") if isinstance(row, dict) else None
    for key in entry.get("keys", []):
        parts = str(key).split(":", 3)
        if parts[0] != "end" or len(parts) != 4 or parts[1] not in lanes:
            continue
        yield (
            f"session_end:{key}",
            m.LaneSessionEnded(
                lane_id=lanes[parts[1]],
                session_id=parts[1],
                terminal=status != "completed",
                ended_at=_timestamp(parts[3]),
            ),
        )


def _timestamp(text: str) -> float:
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0

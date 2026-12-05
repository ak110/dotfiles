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

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.loop import model as m
from agent_toolkit._common import process_tree

_RETRY_SECONDS = 30.0
UNKNOWN = "unknown session"
# 止められた（kill）か失敗した会話の状態。続行を送れないので、引き継いで起動し直す。  # pyfltr: allow-comment
_STOPPED = frozenset({"interrupted", "failed"})
# 担当がもう動かない状態。Noneはagents_serverが会話を知らない（消えた）ことを表す。  # pyfltr: allow-comment
ENDED: frozenset[str | None] = frozenset({"completed", "interrupted", "failed", None})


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


def read_cursor(path: pathlib.Path) -> int:
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("seq", 0)
    except OSError, ValueError, AttributeError:
        return 0
    return value if isinstance(value, int) else 0


def ended(state: m.LoopState, cursor: int) -> tuple[list[tuple[str, m.LaneSessionEnded]], int]:
    """読み位置より後の終了の行を`LaneSessionEnded`にする。  pyfltr: allow-comment

    担当として記録した会話はそのレーンへ当てる。公開の担当でもない会話の終了は、起動の結果を記録する前の担当の
    終了でありうるので、レーンを決めずに渡す（読み位置は進むので、起動の結果を記録する時に照合する）。
    上申の間も起動中の記録は確定しうるので、レーンの相では絞らない。
    """
    lanes: dict[str, str | None] = {lane.session_id: lane.lane_id for lane in state.lanes.values() if lane.session_id}
    known = {pub.session_id for pub in state.publications.values() if pub.session_id}
    events: list[tuple[str, m.LaneSessionEnded]] = []
    latest = cursor
    for entry in children.agents_server().journal(state.scheduler_id):
        seq = entry.get("seq")
        if not isinstance(seq, int) or seq <= cursor:
            continue
        latest = max(latest, seq)
        events.extend(_ends(entry, lanes, known))
    return events, latest


def _ends(entry: dict, lanes: dict[str, str | None], known: set[str]) -> Iterator[tuple[str, m.LaneSessionEnded]]:
    row = entry.get("row")
    status = row.get("status") if isinstance(row, dict) else None
    for key in entry.get("keys", []):
        parts = str(key).split(":", 3)
        if parts[0] != "end" or len(parts) != 4:
            continue
        if parts[1] in known:
            continue
        yield (
            f"session_end:{key}",
            m.LaneSessionEnded(
                lane_id=lanes.get(parts[1]),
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


def gone(state: m.LoopState, now: float) -> list[tuple[str, m.LaneSessionEnded]]:
    """止められたか消えた担当の会話を、報告の無い終了として返す。  pyfltr: allow-comment

    `atk agents kill`で止めた担当は待機記録に終了の行を残さないので、agents_serverの状態の照会で見つける。
    """
    events = []
    for lane in state.lanes.values():
        if not lane.session_id or lane.session_ended or lane.phase not in m.WORKING_PHASES:
            continue
        try:
            current = status(lane.session_id, state.scheduler_id)
        except OSError, ValueError, subprocess.SubprocessError:
            continue
        if current is not None and current not in _STOPPED:
            continue
        ended = m.LaneSessionEnded(lane_id=lane.lane_id, session_id=lane.session_id, terminal=True, ended_at=now)
        events.append((f"session_gone:{lane.session_id}", ended))
    return events


def status(session_id: str, scheduler_id: str) -> str | None:
    """担当の会話の状態を返す。agents_serverが会話を知らなければNone、照会できなければ例外にする。  pyfltr: allow-comment"""
    result = children.atk(["agents", "show", session_id], session_id=scheduler_id, timeout=60)
    if result.returncode == 0:
        value = children.json_output(result).get("status")
        return str(value) if value is not None else ""
    if UNKNOWN in result.stdout + result.stderr:
        return None
    raise ValueError(f"担当の状態を照会できない: {children.tail(result, 300)}")

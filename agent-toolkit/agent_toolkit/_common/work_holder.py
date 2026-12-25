"""WIの着手・一時領域・commitの確認が別々に起動元をたどると、動いている担当の仕事を、確認ごとに違う理由で「持ち主がい
ない」と読む。
続いているかと誰が引き継いだかは、ここだけで決める。
`UNKNOWN`では、どの使う側でも、戻さない・消さない・二重に起動しない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import enum
import sqlite3
from collections.abc import Iterator

from agent_toolkit._common import session_activity, session_launchers, session_registry
from agent_toolkit._common.session_registry import Phase

type Supervisor = tuple[str | None, bool]


class State(enum.StrEnum):
    CONTINUES = "continues"
    ENDED = "ended"
    UNKNOWN = "unknown"


@dataclasses.dataclass(frozen=True)
class Answer:
    state: State
    holder: str | None
    phase: Phase


def launchers(session_id: str) -> Iterator[str]:
    seen = {session_id}
    current = session_id
    while (launcher := session_launchers.launcher_of(current)) is not None and launcher not in seen:
        seen.add(launcher)
        yield launcher
        current = launcher


def _latest(session_id: str) -> tuple[str, Phase]:
    """後任の登録が掃除で消えていれば、前任の状態で決める。 pyfltr: allow-comment(判断の理由)"""
    seen: set[str] = set()
    found: tuple[str, Phase] | None = None
    current: str | None = session_id
    while current is not None and current not in seen:
        seen.add(current)
        try:
            phase = session_registry.resolve_conversation(current).phase
            if found is not None and phase is Phase.MISSING:
                break
            found = current, phase
            current = None if phase in session_registry.ACTIVE_PHASES else session_registry.handoff_successor(current)
        except ValueError:
            return current, Phase.UNREADABLE
    assert found is not None
    return found


def trace(session_id: str, supervisor: Supervisor) -> Answer:
    """担当か、担当の会話のIDを受ける。

    担当の登録を消すのは、終わってから期限を過ぎた掃除だけなので、登録がない担当は終わったと決める。
    停止された担当は`ENDED`でも、成果を受け取る会話が動いていれば`holder`に示す。一時領域だけが残す理由にする。
    スーパーバイザーの状態は上の層にあるため、呼び出し元が渡す。 pyfltr: allow-comment(判断の理由)
    """
    try:
        return _trace(session_id, supervisor)
    except sqlite3.Error:
        return Answer(State.UNKNOWN, None, Phase.UNREADABLE)


def _trace(session_id: str, supervisor: Supervisor) -> Answer:
    own, phase = _latest(session_id)
    if phase in session_registry.ACTIVE_PHASES:
        return Answer(State.CONTINUES, own, phase)
    if phase is Phase.UNREADABLE:
        return Answer(State.UNKNOWN, None, phase)
    if phase is Phase.MISSING:
        return Answer(State.ENDED, None, phase)
    stopped = phase is Phase.STOPPED
    for launcher in launchers(own):
        if launcher == supervisor[0]:
            # 交代したオーケストレーターは停止の記録で残るため、途中の停止は仕事の終わりを表さない。
            # pyfltr: allow-comment(判断の理由)
            if not supervisor[1]:
                return Answer(State.ENDED if phase is Phase.STOPPED else State.UNKNOWN, None, phase)
            return Answer(State.ENDED if phase is Phase.STOPPED else State.CONTINUES, launcher, phase)
        current, launcher_phase = _latest(launcher)
        if launcher_phase in session_registry.ACTIVE_PHASES:
            return Answer(State.ENDED if stopped else State.CONTINUES, current, phase)
        if launcher_phase is Phase.MISSING:
            root = session_activity.recorded_root_process(launcher)
            if root is None:
                break
            if root.exists():
                return Answer(State.ENDED if stopped else State.CONTINUES, launcher, phase)
            return Answer(State.ENDED, None, phase)
        if launcher_phase is Phase.UNREADABLE:
            break
        stopped = stopped or launcher_phase is Phase.STOPPED
    return Answer(State.ENDED if stopped else State.UNKNOWN, None, phase)

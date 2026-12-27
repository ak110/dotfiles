from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Literal

from agent_toolkit._agents_server import turn_state

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state import SessionState

type RepeatedOutput = Literal["repeating", "resumed"]

# 2台のホストに残る応答約16万件では、空行を除いて同じ行が続いたのは最大4行だった。
# 繰り返しに陥った応答は、約7秒で200行に達し、止めなければ3万7千行を超えた（2026-12-28）。
# pyfltr: allow-comment(判断の理由)
SHOWN_LINES = 20
STOP_LINES = 200

ERROR_TYPE = "repeated_output"
RESUME_NOTICE = (
    f"直前の応答は、同じ行を{STOP_LINES}行続けて書いたため、途中で止めて同じ会話を再開した。"
    "裏で動いていたコマンドは止まっていることがあるため、始め直す前に、まだ動いているかを確かめてください。\n"
    "裏の処理の結果と成果物を確かめ、済んだ操作を繰り返さずに残りを進め、所定の返却形式を返してください。\n"
    "裏の処理を待つ時は、待機の宣言を1回だけ書いて応答を終えてください。"
)


def next_action(session_id: str) -> str:
    return f"成果物を確かめてから、`atk agents start --handoff-from {session_id} --step <別のモデルの候補>`で後任を起動する"


class RepeatedOutputError(RuntimeError):
    pass


class RepeatedLines:
    def __init__(self) -> None:
        self.stopping = False
        self.next_message()

    def next_message(self) -> None:
        self.line = ""
        self._rest = ""
        self._count = 0

    @property
    def repeating(self) -> bool:
        return self.stopping or self._count >= SHOWN_LINES

    def feed(self, text: str) -> bool:
        """止める行数に達した後は、行が続く限り真を返す。止める直前の中断が失敗したら、次の行で止める。
        pyfltr: allow-comment(判断の理由)
        """
        reached = False
        *lines, self._rest = (self._rest + text).split("\n")
        for line in filter(None, map(str.strip, lines)):
            self._count = self._count + 1 if line == self.line else 1
            self.line = line
            reached |= self._count >= STOP_LINES
        return reached


def public_state(session: SessionState) -> RepeatedOutput | None:
    if session.repeated_lines.repeating:
        return "repeating"
    return "resumed" if session.repeated_output_resumed else None


def _collapsed(text: str) -> str:
    kept = []
    for line, group in itertools.groupby(filter(str.strip, text.splitlines())):
        count = len(list(group))
        kept.append(line if count < SHOWN_LINES else f"{line}（{count}行続いた）")
    return "\n".join(kept)


def end_turn(session: SessionState) -> None:
    """止めたターンを、1回目は再開を待つ保留に、2回目は失敗にする。
    途中で待つと、終わったと見た側が結果を受け取り、再開と重なるため、一度に書く。
    pyfltr: allow-comment(判断の理由)
    """
    resumes = not session.interrupt_requested and not session.repeated_output_resumed
    session.clear_hold()
    session.status = "interrupted" if session.interrupt_requested else "failed"
    session.agent_message = _collapsed(session.agent_message)
    session.error = {
        "type": ERROR_TYPE,
        "message": f"同じ行を{STOP_LINES}行続けて書いたため、応答を止めた",
    }
    session.record_turn_completed()
    if resumes:
        session.repeated_output_resumed = True
        session.hold_result(
            turn_state.RepeatedOutputWait(
                {"status": session.status, "agent_message": session.agent_message, "error": session.error}
            )
        )
        session.status = "running"
    session.touch()

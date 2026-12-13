"""ターンの途中に届いた人の発話へ、UserPromptSubmitの通常の発話と同じ注記を届ける（Claude Codeのメインだけ）。

ターンの途中に人が送った発話はUserPromptSubmitを経ずに`attachment.type=queued_command`としてセッション記録に書かれ、
発話の区切りを示す通知が1つも届かなかった（2026年12月13日の会話。AWI `20261213-111013-004.md`）。
PostToolUseで前回の読取位置より後の人の`queued_command`を読み、発話ごとに次を返す。

- ターンの途中に発話が届いたことと発話の冒頭を示し、その発話への「発話の理解」を求める通知。
  重複抑止の識別子は発話（`queued_command`の`source_uuid`。なければ記録の行の参照）ごとに変える。
  同じ文面を会話ごとに一度だけ届ける`user_prompt_submit._utterance_notice`とは別に、発話の冒頭を含めて出す。
- その発話を入力にした内容別の注記（呼び出し元が渡す`content_notices`）と作業契約の案内（`work_contract.observe_input`）。
  作業契約の案内はUserPromptSubmitと同じ識別子で記録し、同じ条件で再送する。

読取位置はUserPromptSubmitの時点の記録の長さから始める。前ターンの残りや導入前の発話へは遡って出さない。
状態の読み書きに失敗したら通知を出さずに続け、読めなかった区間は次のhookで同じ位置から取り直す。
Codexは対象外とする（ターンの途中の入力の記録形式の観測がない）。  pyfltr: allow-comment
"""

from __future__ import annotations

import os
import pathlib
lazy from collections.abc import Callable

lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.session_state import update_state
lazy from agent_toolkit._hooks import notice_render, work_contract
lazy from agent_toolkit._hooks.agent_id import is_main_agent_context
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice import _warning_context, formatter, informational, notice_cycle
lazy from agent_toolkit._hooks.termination_evidence_state import QueuedCommand, read_queued_commands

STATE_KEY = "queued_utterance_notices"
_HOOK_ID = "posttooluse"


def _work_contract_notice(body: str, version: str) -> str:
    """作業契約の案内。UserPromptSubmitと同じ識別子（hook・原因名）で記録し、原本の版が変わったときだけ再送する。

    pyfltr: allow-comment
    """
    with notice_cycle(_warning_session_id(), "user_prompt_submit", "main"):
        return informational(formatter("user_prompt_submit")(body, repeat_identity=version))


def _warning_session_id() -> str:
    session_id = _warning_context.get("session_id")
    return session_id if isinstance(session_id, str) else ""


def _identity(command: QueuedCommand) -> str:
    return command.source_uuid or command.reference


def _queued_utterance_notice(command: QueuedCommand) -> str:
    return informational(
        formatter(_HOOK_ID)(notice_render.queued_utterance(prompt=command.prompt), repeat_identity=_identity(command))
    )


def _transcript(payload: dict) -> str | None:
    if (
        not is_main_agent_context(payload)
        or is_codex_payload(payload)
        or is_antigravity_payload(payload)
        or is_delegated(os.environ)
    ):
        return None
    path = payload.get("transcript_path")
    return path if isinstance(path, str) and path else None


def _size(path: str) -> int | None:
    try:
        return pathlib.Path(path).stat().st_size
    except OSError:
        return None


def start_turn(payload: dict, session_id: str) -> None:
    """UserPromptSubmitの時点の記録の長さを読取位置にする。これより前の`queued_command`へは通知しない。

    pyfltr: allow-comment
    """
    path = _transcript(payload)
    size = _size(path) if path is not None else None
    if not session_id or path is None or size is None:
        return

    def record(state: dict) -> dict:
        state[STATE_KEY] = {"transcript_path": path, "offset": size}
        return state

    update_state(session_id, record)


def _take_new(session_id: str, path: str) -> list[QueuedCommand]:
    found: list[QueuedCommand] = []

    def advance(state: dict) -> dict | None:
        record = state.get(STATE_KEY)
        offset = record.get("offset") if isinstance(record, dict) and record.get("transcript_path") == path else None
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            # 読取位置がない会話（導入前に始まったターンなど）は、遡って出さずに今の長さから始める。  pyfltr: allow-comment
            size = _size(path)
            if size is None:
                return None
            state[STATE_KEY] = {"transcript_path": path, "offset": size}
            return state
        try:
            commands, position = read_queued_commands(path, offset)
        except OSError:
            return None
        found.extend(command for command in commands if command.human)
        if position == offset:
            return None
        state[STATE_KEY] = {"transcript_path": path, "offset": position}
        return state

    update_state(session_id, advance)
    return found


def notices(payload: dict, session_id: str, content_notices: Callable[..., list[str]]) -> list[str]:
    """前回の読取位置より後に届いた人の`queued_command`ごとの通知を返す。  pyfltr: allow-comment"""
    path = _transcript(payload)
    if not session_id or path is None:
        return []
    try:
        commands = _take_new(session_id, path)
    except OSError, ValueError:
        return []
    texts: list[str] = []
    for command in commands:
        try:
            contract = work_contract.observe_input(session_id)
        except OSError, ValueError:
            contract = None
        if contract is not None:
            texts.append(_work_contract_notice(*contract))
        texts.extend(content_notices(command.prompt, _HOOK_ID, subject=_identity(command)))
        texts.append(_queued_utterance_notice(command))
    return [text for text in texts if text]

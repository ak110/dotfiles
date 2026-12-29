from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import context_usage, engine_availability, launch_prompts, session_errors
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.cli_turn import CliTurnManager, finalize_turn, hold_for_children
from agent_toolkit._agents_server.result_projection import action_detail
from agent_toolkit._agents_server.state import LaunchKind, SessionState
from agent_toolkit._common import host_homes, message_format

_CONTINUING_REASONS = frozenset({"tool-calls", "unknown"})
_LOST_RESULT = {
    "message": "OpenCodeが会話を圧縮した後、最終の本文を返さずに終わったため、結果が失われた",
    "next_action": "作業ツリーなどの成果を確かめ、結果の報告と残りの作業を同じ担当へ追送で依頼する",
}


def build_command(prompt: str, model: str | None, effort: str | None, conversation_id: str | None) -> list[str]:
    """Windowsでは`opencode.cmd`を経由するため、改行を含む引数はmiseのshimが拒むか`cmd.exe`が改行の後を落とし、`cmd.exe`
    の上限（約8,191文字）を超える引数でも起動に失敗する。 pyfltr: allow-comment(外部制約)
    """
    del prompt
    if not model:
        raise session_errors.DelegateBackendError("OpenCodeのモデルが未設定。工程別のモデル候補を設定する")
    command = ["opencode", "run", "--model", model, "--format", "json", "--auto"]
    if effort is not None:
        command += ["--variant", effort]
    if conversation_id is not None:
        command += ["--session", conversation_id]
    return command


def rate_limited(error: Mapping[str, Any]) -> bool:
    try:
        payload = json.loads(str(error.get("message") or ""))
    except ValueError:
        return False
    data = payload.get("data") if isinstance(payload, dict) and payload.get("name") == "APIError" else None
    return isinstance(data, dict) and data.get("statusCode") == 429


def system_prompt(launch_kind: LaunchKind) -> str:
    root = plugin_roots.SERVER_PLUGIN_ROOT
    sections = [launch_prompts.launch_prompt(launch_kind), launch_prompts.cli_runtime_instructions(root)]
    sections.append(f"agent-toolkit plugin root: {root}\nagent-toolkitのスキルと内部資源はこのルートから読む。")
    for path, body in launch_prompts.user_rules(host_homes.claude_config_dir()):
        sections.append(message_format.auto_message(body, source="agents-server", kind="rules", attributes={"path": str(path)}))
    return "\n\n".join(sections)


@dataclasses.dataclass
class _Step:
    summary: bool = False
    text: str = ""
    reason: str | None = None

    @property
    def ended(self) -> bool:
        return self.reason is not None and self.reason not in _CONTINUING_REASONS


@dataclasses.dataclass
class _Turn:
    """OpenCode 1.19.6は、コンテキストの上限を超えると`error`を出した後に会話を圧縮して続ける。

    圧縮の要約は、`error`の次のステップか、`compaction_continue`の印を持つ定型文の直前のステップとして届く。
    続けて完了した時も終了コードは1になる。 pyfltr: allow-comment(外部制約)
    """

    seq: int
    steps: list[_Step] = dataclasses.field(default_factory=list)
    error: dict[str, Any] | None = None
    recovered: bool = False
    compacting: bool = False
    continuing: bool = False

    @property
    def message(self) -> str:
        return "".join(step.text for step in self.steps if not step.summary)

    @property
    def lost(self) -> bool:
        compacted = any(step.summary and step.ended for step in self.steps)
        return compacted and not any(step.ended and step.text.strip() for step in self.steps if not step.summary)

    def fail(self, error: Any) -> None:
        self.continuing = False
        if self.error is None or self.compacting:
            self.error = {"message": error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)}
            self.compacting = isinstance(error, dict) and error.get("name") == "ContextOverflowError"

    def start_step(self) -> None:
        self.continuing = self.compacting
        if self.compacting and self.steps and self.steps[-1].reason is None:
            self.steps.pop()
        self.steps.append(_Step(summary=self.compacting))

    def add_text(self, part: Mapping[str, Any]) -> None:
        if part.get("synthetic") is True:
            metadata = part.get("metadata")
            if self.steps and isinstance(metadata, dict) and metadata.get("compaction_continue") is True:
                self.steps[-1].summary = True
            return
        if not self.steps:
            self.steps.append(_Step())
        self.steps[-1].text += str(part.get("text") or "")

    def finish_step(self, reason: object) -> None:
        if not self.steps:
            self.steps.append(_Step())
        self.steps[-1].reason = str(reason)
        if self.compacting:
            self.recovered = True
            self.error = None
            self.compacting = False

    def succeeded(self, returncode: int | None) -> bool:
        return returncode == 0 or returncode == 1 and self.recovered and self.steps[-1].ended


class OpenCodeManager(CliTurnManager):
    ENGINE = "opencode"
    NAME = "OpenCode CLI"
    LOG = logging.getLogger("agent-toolkit.agents-server.opencode")

    RECORD_INPUT = True
    PROMPT_STDIN = True
    build_command = staticmethod(build_command)
    system_prompt = staticmethod(system_prompt)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._turns: dict[str, _Turn] = {}

    def _turn(self, session: SessionState) -> _Turn:
        turn = self._turns.get(session.session_id)
        if turn is None or turn.seq != session.turn_seq:
            turn = self._turns[session.session_id] = _Turn(session.turn_seq)
        return turn

    @staticmethod
    def unavailable_reason(session: SessionState) -> str | None:
        error = engine_availability.failure_error(session)
        if error is not None and rate_limited(error):
            return str(error["message"])
        return engine_availability.model_rejection(error or {}) or CliTurnManager.unavailable_reason(session)

    @staticmethod
    def event_session_id(payload: dict[str, Any]) -> str | None:
        value = payload.get("sessionID")
        return value if isinstance(value, str) and value else None

    async def process_event(self, session: SessionState, payload: dict[str, Any], *, stderr: str = "") -> bool:
        del stderr
        kind = payload.get("type")
        part = payload.get("part")
        part = part if isinstance(part, dict) else {}
        turn = self._turn(session)
        if kind == "error":
            turn.fail(payload.get("error"))
        elif kind == "step_start":
            turn.start_step()
        if kind in {"text", "reasoning", "tool_use"}:
            session.observe_model_output()
            text = part.get("text")
            if kind == "text":
                turn.add_text(part)
                if turn.steps and turn.steps[-1].summary:
                    session.cli_prompt_digest = None
                session.agent_message = turn.message
            if isinstance(text, str) and text and part.get("synthetic") is not True:
                session.set_progress(text)
            if kind == "tool_use":
                tool = str(part.get("tool") or "tool")
                state = part.get("state")
                detail = action_detail(state.get("input") if isinstance(state, dict) else None)
                session.last_action = f"{tool}: {detail}" if detail else tool
            session.status = "running"
            session.touch()
            await self._notify_waiters()
        if kind == "step_finish":
            turn.finish_step(part.get("reason"))
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                total = context_usage.valid_number(tokens.get("total"))
                context_usage.record_context_usage(session, total, None)
        if turn.compacting:
            session.cli_prompt_digest = None
        session.agent_message = turn.message
        return False

    def interrupted_error(self, session: SessionState) -> dict[str, Any] | None:
        turn = self._turn(session)
        self._turns.pop(session.session_id, None)
        return None if turn.continuing else turn.error

    def finish_process(self, session: SessionState, returncode: int | None, stderr: str, finalized: bool) -> None:
        del finalized
        turn = self._turn(session)
        self._turns.pop(session.session_id, None)
        error = turn.error
        if error is None:
            if not turn.succeeded(returncode) or not turn.message.strip() and not turn.lost:
                raise session_errors.DelegateBackendError(
                    f"OpenCode CLI returned no successful assistant output: exit={returncode}, stderr={stderr}"
                )
            error = dict(_LOST_RESULT) if turn.lost else None
        if error is not None:
            if stderr:
                error["stderr"] = stderr
            finalize_turn(session, {"status": "failed", "agent_message": turn.message, "error": error})
            return
        finalize_turn(session, {"status": "completed", "agent_message": turn.message, "error": None})
        hold_for_children(session)

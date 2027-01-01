from __future__ import annotations

import asyncio
import datetime
import hashlib
import logging
from collections.abc import AsyncGenerator
from typing import Any

from agent_toolkit._agents_server import (
    context_usage,
    engine_availability,
    engine_types,
    gemini,
    repeated_output,
)
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.antigravity_acp import AcpSession
from agent_toolkit._agents_server.cli_turn import CliTurnManager, decode_event, finalize_turn, hold_for_children
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.launch_prompts import (
    LIGHTWEIGHT_LAUNCH_KINDS,
    PUBLIC_WAIT_NOTICE,
    cli_runtime_instructions,
    launch_prompt,
    python_runtime_instructions,
    user_rules,
)
from agent_toolkit._agents_server.session_errors import ActionableRuntimeError, DelegateBackendError, SessionOwnerGoneError
from agent_toolkit._agents_server.state import LaunchKind, SessionState
from agent_toolkit._common import antigravity_cli, host_homes
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.next_action import ActionableError

_AUTO_APPROVE = "--dangerously-skip-permissions"

SCRIPT_INPUT_NOTICE = auto_message(
    "複数行のスクリプトは、`python -c`や`node -e`の引用符の中に書かず、"
    "クォート付きヒアドキュメント（例: `uv run --no-project python - <<'EOF'`）で標準入力から渡す"
    "（PowerShellでは、ファイルへ書いて実行する）。",
    source="agent-toolkit",
    kind="script-input",
)


def _delegation_binary(environment: dict[str, str]) -> str:
    try:
        return antigravity_cli.binary(environment)
    except FileNotFoundError as error:
        raise ActionableRuntimeError(str(error), next_action="agyを導入して認証を済ませ、起動元のPATHへ加える") from error


def _system_prompt(launch_kind: LaunchKind) -> str:
    root = plugin_roots.SERVER_PLUGIN_ROOT
    parts = [
        launch_prompt(launch_kind, auto_resume=False),
        PUBLIC_WAIT_NOTICE,
        SCRIPT_INPUT_NOTICE,
        cli_runtime_instructions(root),
    ]
    if launch_kind in LIGHTWEIGHT_LAUNCH_KINDS:
        parts.append(python_runtime_instructions())
    return "\n\n".join(parts)


def _user_rules() -> str:
    parts: list[str] = []
    for path, body in user_rules(host_homes.claude_config_dir(), include_claude=True):
        parts.append(auto_message(body, source="agents-server", kind="user-rules", attributes={"path": str(path)}))
    return "\n\n".join(parts)


def result_values(session: SessionState, payload: dict[str, Any]) -> engine_types.TurnResult:
    stop = payload.get("stopReason")
    agent_message = session.agent_message
    if stop == "end_turn" and (notice := antigravity_cli.quota_notice(agent_message)) is not None:
        resets_at = antigravity_cli.quota_resets_at(notice, datetime.datetime.now(datetime.UTC))
        window = {} if resets_at is None else {"resetsAt": resets_at.astimezone().isoformat()}
        return {"status": "failed", "agent_message": agent_message, "error": {"message": notice, "usageLimit": window}}
    if stop == "end_turn" and agent_message.strip():
        return {"status": "completed", "agent_message": agent_message, "error": None}
    if stop == "cancelled":
        return {"status": "interrupted", "agent_message": agent_message, "error": None}
    message = f"Antigravity ACP ended without an assistant result (stopReason={stop})"
    return {"status": "failed", "agent_message": agent_message, "error": {"message": message}}


async def _record_third_party_limit(session: SessionState) -> None:
    """third-party上限の失敗を、同じ系統のagyのモデルをリセットまで外す利用枠の観測として残す。

    候補ごとの除外の記録は工程と候補で分かれるため、同じ上限を共有する他のモデルと工程の起動を止められない。
    pyfltr: allow-comment(判断の理由)
    """
    error = engine_availability.failure_error(session)
    if error is None or not isinstance(window := error.get("usageLimit"), dict):
        return
    notice = str(error.get("message") or "")
    resets_at = engine_availability.usage_limit_resets_at(window)
    if resets_at is None or not antigravity_cli.third_party_notice(notice):
        return
    try:
        await run_file_operation(antigravity_cli.record_third_party_limit, session.model, notice, resets_at.timestamp())
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).warning("agyのthird-party上限の観測を省略し、候補ごとの除外だけで続ける: %s", error)


class AntigravityManager(CliTurnManager):
    ENGINE = "agy"
    NAME = "Antigravity CLI"
    LOG = logging.getLogger("agent-toolkit.agents-server.antigravity")
    INTERACTIVE_STDIO = True
    RECORD_INPUT = True
    system_prompt = staticmethod(_system_prompt)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._acp: dict[str, AcpSession] = {}
        self._rules: dict[str, str] = {}
        self._new_text: set[str] = set()
        self._api_key_processes: set[asyncio.subprocess.Process] = set()

    @staticmethod
    def unavailable_reason(session: SessionState) -> str | None:
        error = engine_availability.failure_error(session)
        if error is not None and isinstance(window := error.get("usageLimit"), dict):
            notice = str(error.get("message") or "")
            return antigravity_cli.describe_quota(notice, engine_availability.usage_limit_resets_at(window))
        return engine_availability.model_rejection(error or {}) or CliTurnManager.unavailable_reason(session)

    @staticmethod
    def build_command(prompt: str, model: str | None, effort: str | None, conversation_id: str | None) -> list[str]:
        del prompt, model, effort, conversation_id
        return ["agy", "acp", _AUTO_APPROVE]

    async def prepare_command(
        self, prompt: str, model: str | None, effort: str | None, conversation_id: str | None, environment: dict[str, str]
    ) -> list[str]:
        subscription = antigravity_cli.launch_environment(environment)
        environment.clear()
        environment.update(subscription)
        executable = await run_file_operation(_delegation_binary, environment)
        command = self.build_command(prompt, model, effort, conversation_id)
        return [executable, *command[1:]]

    async def events(
        self,
        process: asyncio.subprocess.Process,
        cwd: str,
        prompt: str,
        model: str | None,
        effort: str | None,
        conversation_id: str | None,
        launch_kind: LaunchKind,
    ) -> AsyncGenerator[dict[str, Any]]:
        acp = AcpSession(process)
        try:
            rules = await run_file_operation(_user_rules)
            digest = hashlib.sha256(rules.encode()).hexdigest()
            system = f"{self.system_prompt(launch_kind)}\n\n{rules}" if conversation_id is None else ""
            api_key = process in self._api_key_processes
            name = await acp.open(cwd, conversation_id, system, model, effort, api_key=api_key)
            if conversation_id is not None and self._rules.get(name) != digest:
                prompt = f"{rules}\n\n{prompt}" if rules else prompt
            yield {"method": "session/ready", "params": {"sessionId": name}}
            self._acp[name] = acp
            async for event in acp.prompt(prompt):
                self._rules[name] = digest
                yield event
        finally:
            self._api_key_processes.discard(process)
            if self._acp.get(acp.session_id) is acp:
                self._acp.pop(acp.session_id, None)
            self._new_text.discard(acp.session_id)
            acp.turn_done.set()
            await acp.close_input()

    def use_api_key(self, process: asyncio.subprocess.Process) -> None:
        self._api_key_processes.add(process)

    async def _interrupt_locked(self, session: SessionState) -> None:
        if session.terminal:
            return
        session.interrupt_requested = True
        self._cancelled_turns[session.session_id] = session.turn_seq
        session.touch()
        try:
            if (acp := self._acp.get(session.session_id)) is None:
                await super()._interrupt_locked(session)
            else:
                await acp.cancel()
        except BaseException as error:
            session.interrupt_requested = False
            if isinstance(error, ConnectionError):
                raise ActionableError(
                    "Antigravity ACPとの通信が終了し、中断要求の到達を確認できない。",
                    next_action="先行ターンの終了を`atk agents wait`で確認する",
                ) from error
            raise
        finally:
            await self._notify_waiters()

    @staticmethod
    def event_session_id(payload: dict[str, Any]) -> str | None:
        return payload["params"]["sessionId"] if payload.get("method") == "session/ready" else None

    async def process_event(self, session: SessionState, payload: dict[str, Any], *, stderr: str = "") -> bool:
        if payload.get("method") == "session/update":
            await self._update(session, payload.get("params"))
        elif isinstance(body := payload.get("result"), dict):
            if session.gemini_connection and (
                not session.current_turn_output_observed
                and gemini.payment_required_notice(session.agent_message)
                or gemini.interrupted_by_rejection(session.agent_message)
            ):
                raise DelegateBackendError("Gemini API: HTTP 402")
            usage = body.get("usage")
            if session.context_tokens is None and isinstance(usage, dict):
                context_usage.record_context_usage(session, usage.get("totalTokens"), session.context_window)
            interrupted = session.interrupt_requested
            result = result_values(session, body)
            if stderr and isinstance(error := result["error"], dict):
                error["stderr"] = stderr
            finalize_turn(session, result)
            await _record_third_party_limit(session)
            if not interrupted:
                hold_for_children(session)
            await self._notify_waiters()
            return True
        return False

    async def _update(self, session: SessionState, params: object) -> None:
        if not isinstance(params, dict) or params.get("sessionId") != session.session_id:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            context_usage.record_context_usage(session, update.get("used"), update.get("size"))
        elif kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text" and isinstance(text := content.get("text"), str):
                if session.session_id in self._new_text:
                    self._new_text.discard(session.session_id)
                    session.agent_message = ""
                session.agent_message += text
                repeated = session.repeated_lines.feed(text)
                pending = antigravity_cli.quota_notice_pending(session.agent_message)
                if not pending:
                    session.observe_model_output()
                session.set_progress(session.agent_message)
                await self._notify_waiters()
                if repeated and not session.interrupt_requested:
                    raise repeated_output.RepeatedOutputError
        elif kind in {"tool_call", "agent_thought_chunk"}:
            # 裏の処理の完了で再開した応答は、ツールを呼ばずに思考から始まることがある。
            # `tool_call_update`と`usage_update`は1つの応答の途中にも届くため、区切りにしない。 pyfltr: allow-comment(外部制約)
            self._new_text.add(session.session_id)
            session.repeated_lines.next_message()
            first_output = not session.current_turn_output_observed
            session.observe_model_output()
            if first_output:
                session.touch()
            await self._notify_waiters()


__all__ = ["AntigravityManager", "SessionOwnerGoneError", "decode_event"]

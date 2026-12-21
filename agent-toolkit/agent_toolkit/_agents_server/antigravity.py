from __future__ import annotations

import asyncio
import dataclasses
import datetime
import hashlib
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from typing import Any

from agent_toolkit._agents_server import (
    context_usage,
    engine_availability,
    engine_types,
    gemini,
    launch_requests,
    result_projection,
    resume_waits,
)
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.antigravity_acp import AcpSession
from agent_toolkit._agents_server.cli_turn import CliTurnManager, decode_event, finalize_turn
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.launch_prompts import (
    LIGHTWEIGHT_LAUNCH_KINDS,
    PUBLIC_WAIT_NOTICE,
    cli_runtime_instructions,
    launch_prompt,
    python_runtime_instructions,
)
from agent_toolkit._agents_server.session_errors import ActionableRuntimeError, DelegateBackendError, SessionOwnerGoneError
from agent_toolkit._agents_server.state import LaunchKind, SessionState
from agent_toolkit._common import antigravity_cli, host_homes
from agent_toolkit._common.message_format import auto_message
from agent_toolkit._common.next_action import ActionableError

_AUTO_APPROVE = "--dangerously-skip-permissions"


@dataclasses.dataclass(frozen=True)
class _HeldReply:
    prompt: str
    delivery_id: str | None = None


def _delegation_binary(environment: dict[str, str]) -> str:
    try:
        return antigravity_cli.binary(environment)
    except FileNotFoundError as error:
        raise ActionableRuntimeError(str(error), next_action="agyを導入して認証を済ませ、起動元のPATHへ加える") from error


def _system_prompt(launch_kind: LaunchKind) -> str:
    root = plugin_roots.SERVER_PLUGIN_ROOT
    parts = [
        launch_prompt(launch_kind),
        PUBLIC_WAIT_NOTICE,
        cli_runtime_instructions(root),
        f"agent-toolkit plugin root: {root}",
    ]
    if launch_kind in LIGHTWEIGHT_LAUNCH_KINDS:
        parts.append(python_runtime_instructions())
    return "\n\n".join(parts)


def _user_rules() -> str:
    parts: list[str] = []
    config = host_homes.claude_config_dir()
    candidates = [config / "CLAUDE.md", *sorted((config / "rules").rglob("*.md"))]
    for path in candidates:
        if not path.is_file() or path.is_relative_to(config / "rules" / "agent-toolkit"):
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            logging.getLogger(__name__).warning(
                "ユーザー規範を読めません: %s: %s\n"
                "次の操作: 対象ファイルの読取権限とUTF-8を復旧する。復旧後の追送時に規範を再取得する。",
                path,
                error,
            )
            continue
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
    """third-party上限の失敗を、同じ系統のagyのモデルをリセットまで外す利用枠の観測として残す。  pyfltr: allow-comment

    候補ごとの除外の記録は工程と候補で分かれるため、同じ上限を共有する他のモデルと工程の起動を止められない。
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
        self._held_replies: dict[str, list[str | _HeldReply]] = {}
        self._api_key_processes: set[asyncio.subprocess.Process] = set()
        self.before_held_reply: Callable[[SessionState], Awaitable[None]] | None = None
        self.on_held_reply_undelivered: Callable[[str, str, str, str], None] | None = None

    def has_held_replies(self, session_id: str | None = None) -> bool:
        if session_id is not None:
            return bool(self._held_replies.get(session_id))
        return any(self._held_replies.values())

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

    def format_turn_prompt(self, launch_kind: LaunchKind, prompt: str) -> str:
        del launch_kind
        return prompt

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
            self._api_key_processes.discard(process)
            name = await acp.open(cwd, conversation_id, system, model, effort, api_key=api_key)
            self._acp[name] = acp
            if conversation_id is not None and self._rules.get(name) != digest:
                prompt = f"{rules}\n\n{prompt}" if rules else prompt
            self._rules[name] = digest
            yield {"method": "session/ready", "params": {"sessionId": name}}
            async for event in acp.prompt(prompt):
                yield event
        finally:
            if self._acp.get(acp.session_id) is acp:
                self._acp.pop(acp.session_id, None)
            self._new_text.discard(acp.session_id)
            acp.turn_done.set()
            await acp.close_input()

    def use_api_key(self, process: asyncio.subprocess.Process) -> None:
        self._api_key_processes.add(process)

    async def prepare_active_reply(self, session: SessionState) -> None:
        del session
        raise result_projection.resend_after_wait("Antigravity ACPの先行turnの終了を確認できない。追送はまだ送っていない。")

    async def interrupt(self, session: SessionState) -> None:
        if session.terminal:
            return
        session.interrupt_requested = True
        session.touch()
        try:
            if (acp := self._acp.get(session.session_id)) is None:
                await super().interrupt(session)
            else:
                try:
                    await acp.cancel()
                except ConnectionError as error:
                    raise ActionableError(
                        "Antigravity ACPとの通信が終了し、中断要求の到達を確認できない。",
                        next_action="先行turnの終了を`atk agents wait`で確認する",
                    ) from error
        finally:
            session.interrupt_requested = False
            await self._notify_waiters()

    async def send_message(
        self, session: SessionState, prompt: str, *, delivery_id: str | None = None
    ) -> engine_types.CliReply:
        """実行中のturnへの追送は取り消さずに預かり、それ以外は保留した待機結果を引き継いで同じ会話へ配送する。

        ACPには実行中のturnへ指示を足す手段がなく（agy 1.5.30の`initialize`の能力にも無い）、
        2本目の`session/prompt`は先行turnを置き換えるため、
        預かった追送は先行turnの終了後に受付順で1つの次のturnとして渡す。
        追送のたびに`session/cancel`で先行turnを取り消していた間は、オーケストレーターの追送ごとに
        レーン担当の計画・実装が途中で失われた（WI 20261214-040635-005）。  pyfltr: allow-comment
        """
        validate_prompt(prompt)
        async with session.turn_control_lock:
            # 預かりが残る間は、終了済みのsessionへの追送も預かりの後ろへ並べて受付順を保つ。  pyfltr: allow-comment
            if session.session_id in self._held_replies or (not session.terminal and session.session_id in self._acp):
                await launch_requests.reject_stale_role_reply(session)
                self._hold_reply(session, prompt, delivery_id=delivery_id)
                return {"delivery": "queued", "previous_result": {}}
        return await self._send_now(session, prompt)

    async def _send_now(self, session: SessionState, prompt: str) -> engine_types.CliReply:
        held = resume_waits.HeldTurn.capture(session)
        if held is not None:
            resume_waits.finalize_pending_result(session, touch=False)
        try:
            return await super().send_message(session, prompt)
        except BaseException:
            if held is not None:
                held.restore(session)
            raise

    def _hold_reply(self, session: SessionState, prompt: str, *, delivery_id: str | None = None) -> None:
        queue = self._held_replies.setdefault(session.session_id, [])
        queue.append(_HeldReply(prompt, delivery_id))
        if len(queue) == 1:
            task = asyncio.create_task(self._deliver_held_replies(session))
            self._tasks.add(task)
            task.add_done_callback(self._forget_task)

    def _record_undelivered_held_replies(
        self, session: SessionState, items: Sequence[str | _HeldReply], *, stage: str, reason: str
    ) -> None:
        if not items:
            return
        if self.on_held_reply_undelivered is not None:
            for item in items:
                if isinstance(item, _HeldReply) and item.delivery_id is not None:
                    try:
                        self.on_held_reply_undelivered(session.session_id, item.delivery_id, stage, reason)
                    except (OSError, TimeoutError, ValueError) as record_error:
                        self.LOG.warning(
                            "未配送の預かり追送を配送記録へ保存できない: session_id=%s delivery_id=%s error=%s",
                            session.session_id,
                            item.delivery_id,
                            record_error,
                        )
        undelivered = len(items)
        session.error = {
            **(session.error or {}),
            "heldRepliesNotDelivered": undelivered,
            "message": f"預かった追送{undelivered}件で次のturnを開始できず、配送していない: {reason}",
            "nextAction": "`atk agents wait`で先行turnの結果を受け取り、預けた追送を同じ本文で再送する",
        }
        session.touch()

    async def _deliver_held_replies(self, session: SessionState) -> None:
        session_id = session.session_id
        queue = self._held_replies.get(session_id)
        in_flight: list[str | _HeldReply] = []
        starting_turn_seq = session.turn_seq
        try:
            while queue:
                turn = next((task for task in self._tasks if self._task_sessions.get(task) == session_id), None)
                if turn is not None and not turn.done():
                    # 待つ側の取り消しで先行turnを止めないよう、turnの完了だけを観測する。  pyfltr: allow-comment
                    await asyncio.wait({turn})
                if self.sessions.get(session_id) is not session:
                    self.LOG.warning(
                        "預かった追送を渡す前にsessionが解放された: session_id=%s count=%d", session_id, len(queue)
                    )
                    self._record_undelivered_held_replies(
                        session,
                        list(queue),
                        stage="held_session_released",
                        reason="預かった追送を渡す前にsessionが解放された",
                    )
                    return
                if self.before_held_reply is not None:
                    await self.before_held_reply(session)
                items = list(queue)
                del queue[: len(items)]
                if not queue and self._held_replies.get(session_id) is queue:
                    self._held_replies.pop(session_id, None)
                prompts = [item.prompt if isinstance(item, _HeldReply) else item for item in items]
                starting_turn_seq = session.turn_seq
                in_flight = items
                await self._send_now(session, "\n\n".join(prompts))
                in_flight = []
        except asyncio.CancelledError:
            remaining = [
                *(in_flight if session.turn_seq == starting_turn_seq else ()),
                *(queue if queue is not None and self._held_replies.get(session_id) is queue else ()),
            ]
            if remaining:
                self.LOG.warning(
                    "預かった追送を渡す前に預かりタスクが取り消された: session_id=%s count=%d",
                    session_id,
                    len(remaining),
                )
                self._record_undelivered_held_replies(
                    session,
                    remaining,
                    stage="held_cancelled",
                    reason="預かった追送を渡す前に管理処理が取り消された",
                )
            raise
        except Exception as error:  # noqa: BLE001  # 呼出元へ返せないため、未配送をsessionのerrorと配送記録で示す
            self.LOG.exception("預かった追送で次のturnを開始できない: session_id=%s", session_id)
            remaining = [
                *(in_flight if session.turn_seq == starting_turn_seq else ()),
                *(queue if queue is not None and self._held_replies.get(session_id) is queue else ()),
            ]
            self._record_undelivered_held_replies(session, remaining, stage="held_start_failed", reason=str(error))
        finally:
            if queue is not None and self._held_replies.get(session_id) is queue:
                self._held_replies.pop(session_id, None)
            await self._notify_waiters()

    @staticmethod
    def event_session_id(payload: dict[str, Any]) -> str | None:
        return payload["params"]["sessionId"] if payload.get("method") == "session/ready" else None

    async def process_event(self, session: SessionState, payload: dict[str, Any]) -> bool:
        if payload.get("method") == "session/update":
            await self._update(session, payload.get("params"))
        elif isinstance(body := payload.get("result"), dict):
            if (
                session.gemini_connection
                and not session.current_turn_output_observed
                and gemini.payment_required_notice(session.agent_message)
            ):
                raise DelegateBackendError("Gemini API: HTTP 402")
            usage = body.get("usage")
            if session.context_tokens is None and isinstance(usage, dict):
                context_usage.record_context_usage(session, usage.get("totalTokens"), session.context_window)
            finalize_turn(session, result_values(session, body))
            await _record_third_party_limit(session)
            if session.result_contract_recovery_pending:
                # 形式回復が保持した今回の本文を、孫待機用の旧状態で上書きしない。
                await self._notify_waiters()
                return True
            if session.status == "completed" and resume_waits.has_pending_auto_resume_targets(session):
                resume_waits.begin_auto_resume_wait(
                    session, {"status": session.status, "agent_message": session.agent_message, "error": session.error}
                )
                session.status = "running"
                session.touch()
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
                # 上限の通知になりうる最終行はモデル出力に数えず、起動の判定を終了まで待たせる。 pyfltr: allow-comment
                pending = antigravity_cli.quota_notice_pending(session.agent_message)
                if not pending:
                    session.observe_model_output()
                session.set_progress(session.agent_message)
                await self._notify_waiters()
        elif kind in {"tool_call", "agent_thought_chunk"}:
            if kind == "tool_call":
                self._new_text.add(session.session_id)
            first_output = not session.current_turn_output_observed
            session.observe_model_output()
            if first_output:
                session.touch()
            await self._notify_waiters()


def check_dependencies() -> None:
    """コマンド列の構築を通し、モジュールの読み込みだけで失敗しないことを確かめる。"""
    AntigravityManager.build_command("", None, None, None)


__all__ = ["AntigravityManager", "SessionOwnerGoneError", "check_dependencies", "decode_event"]

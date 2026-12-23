from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import datetime
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Literal

from agent_toolkit._agents_server import result_types, turn_state
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries, ContextPrefix
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.logging_config import redact_diagnostic_values
from agent_toolkit._agents_server.result_projection import nonempty_error, with_result_next_action
from agent_toolkit._common import session_registry, startup_features

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionState

ResumeDelivery = Literal["reply_started", "reply_failed", "reply_ambiguous"]
TicketOutcome = Literal["delivered", "withdrawn", "interrupted"]


def local_now() -> str:
    return datetime.datetime.now().astimezone().isoformat()


class ResumePrompt:
    def __init__(self, prompt: str) -> None:
        validate_prompt(prompt)
        self._next_ticket = 1
        self._current: tuple[int, str, asyncio.Event] | None = (
            self._next_ticket,
            prompt,
            asyncio.Event(),
        )
        self._changed = asyncio.Event()
        self._closed = False
        self._delivery: ResumeDelivery | None = None
        self.before_send_error: dict[str, Any] | None = None
        self._sending: int | None = None
        self._outcomes: dict[int, TicketOutcome] = {}
        self._watchers: dict[int, list[Callable[[TicketOutcome], None]]] = {}
        self.context: ContextPrefix | None = None
        self.deliveries = ContextDeliveries()
        self._delivered: str | None = None

    def again(self) -> ResumePrompt | None:
        """エンジンが依頼を読む前に終わった時に、起動し直したエンジンへ渡す要求を返す。  pyfltr: allow-comment"""
        if self._delivered is None:
            return self
        if type(self) is not ResumePrompt:
            return None
        prompt = ResumePrompt(self._delivered)
        prompt.context, prompt.deliveries = self.context, self.deliveries
        return prompt

    @property
    def delivery(self) -> ResumeDelivery:
        """要求ごとに確定した配送結果を返す。未配送で終了した要求は開始失敗とする。"""
        return self._delivery or "reply_failed"

    def record_delivery(self, delivery: ResumeDelivery) -> None:
        if self._delivery is not None and self._delivery != delivery:
            raise RuntimeError("再開要求の配送結果は確定済みです")
        self._delivery = delivery

    def watch(self, ticket: int, callback: Callable[[TicketOutcome], None]) -> None:
        """要求の扱いが決まった時に一度だけ呼ぶ。既に決まっていればすぐに呼ぶ。  pyfltr: allow-comment"""
        if (outcome := self._outcomes.get(ticket)) is not None:
            callback(outcome)
            return
        self._watchers.setdefault(ticket, []).append(callback)

    def _settle(self, ticket: int, outcome: TicketOutcome) -> None:
        if ticket in self._outcomes:
            return
        self._outcomes[ticket] = outcome
        for callback in self._watchers.pop(ticket, ()):
            callback(outcome)

    @property
    def initial_ticket(self) -> int:
        return 1

    def submit_or_observe(self, prompt: str) -> tuple[int | None, asyncio.Event | None]:
        validate_prompt(prompt)
        if self._closed:
            return None, None
        if self._current is not None:
            return None, self._changed
        self._next_ticket += 1
        ticket = self._next_ticket
        self._current = (ticket, prompt, asyncio.Event())
        self._signal_change()
        return ticket, None

    def cancel(self, ticket: int) -> None:
        current = self._current
        if current is None or current[0] != ticket:
            return
        current[2].set()
        if self._sending == ticket:
            return
        self._settle(ticket, "withdrawn")
        self._current = None
        self._signal_change()

    def close(self) -> None:
        self._closed = True
        current = self._current
        self._current = None
        if current is not None:
            if self._sending != current[0]:
                self._settle(current[0], "withdrawn")
            current[2].set()
        self._signal_change()

    async def deliver(self, sender: Callable[[str], Coroutine[Any, Any, None]]) -> None:
        while True:
            current = self._current
            if current is None:
                if self._closed:
                    raise asyncio.CancelledError
                changed = self._changed
                await changed.wait()
                continue
            ticket, prompt, cancelled = current
            self._sending = ticket
            delivery_task = asyncio.create_task(sender(self.context.apply(prompt) if self.context is not None else prompt))
            cancellation_task = asyncio.create_task(cancelled.wait())
            try:
                done, _ = await asyncio.wait(
                    {delivery_task, cancellation_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if delivery_task not in done:
                    delivery_task.cancel()
                    await asyncio.gather(delivery_task, return_exceptions=True)
                    if delivery_task.cancelled():
                        continue
                delivery_task.result()
                self._settle(ticket, "delivered")
                self._delivered = prompt
                if self.context is not None:
                    self.deliveries.record(self.context)
                self.record_delivery("reply_started")
                self._closed = True
                return
            except BaseException:
                self._settle(ticket, "interrupted")
                delivery_task.cancel()
                await asyncio.gather(delivery_task, return_exceptions=True)
                raise
            finally:
                self._settle(ticket, "interrupted")
                self._sending = None
                if self._current is current:
                    self._current = None
                self._signal_change()
                cancellation_task.cancel()
                await asyncio.gather(cancellation_task, return_exceptions=True)

    def _signal_change(self) -> None:
        changed = self._changed
        self._changed = asyncio.Event()
        changed.set()


class PreviousResult(dict[str, Any]):
    def __init__(self, payload: Mapping[str, Any], origin: SessionResumeState) -> None:
        super().__init__(payload)
        self.origin = origin

    @property
    def end(self) -> tuple[int, str] | None:
        return (self.origin.turn_seq, self.origin.finalized_at) if self.origin.finalized_at is not None else None


@dataclasses.dataclass(frozen=True)
class SessionResumeState:
    session_id: str
    cwd: str
    model: str | None
    effort: str | None
    engine: str
    fast_mode: bool | None = None
    codex_model_provider: str | None = None
    codex_subscription_provider: str | None = None
    codex_state_provider: str | None = None
    claude_api_env_file: str | None = None
    gemini_connection: str | None = None
    claude_connection: str | None = None
    claude_subscription_retry_at: float | None = None
    confirmed_connection: str | None = None
    claude_role: str | None = None
    model_type: str | None = None
    model_override_record: str | None = None
    launch_kind: LaunchKind = "delegate"
    startup_profile: startup_features.StartupProfile | None = None
    launch_preference: dict[str, Any] | None = None
    last_model_response_at: str | None = None
    handoff_predecessor: str | None = None
    preferred_codex_quota: dict[str, Any] | None = None

    label: str = ""
    prompt: str = ""
    explicit_role_model: bool | None = None
    task_role: str | None = None
    followup_prompts: tuple[str, ...] = ()
    final_responses: tuple[tuple[int, str], ...] = ()
    terminal_error: str | None = None
    effort_history: tuple[tuple[str, str, str, str], ...] = ()
    effort_levels: tuple[str, ...] = ()

    created_at: str | None = None
    started_at: str | None = dataclasses.field(default_factory=local_now)
    updated_at: str | None = dataclasses.field(default_factory=local_now)
    output_updated_at: str | None = None
    context_tokens: int | float | None = None
    context_window: int | float | None = None
    turn_seq: int = 0
    excluded_candidates: frozenset[ModelCandidate] = dataclasses.field(default_factory=frozenset)
    status: result_types.ResumeStatus = ""
    agent_message: str = ""
    last_action: str = ""
    error: Any = None
    finalized_at: str | None = None
    result_delivered: bool = False
    retention_deadline: float | None = None
    result_contract_recovery_consumed: bool = False
    context_deliveries: tuple[tuple[str, str], ...] = ()
    model_output_observed: bool = False

    @classmethod
    def from_session(cls, session: SessionState) -> SessionResumeState:
        return cls(
            session_id=session.session_id,
            cwd=session.cwd,
            model_type=session.model_type,
            model_override_record=session.model_override_record,
            launch_kind=session.launch_kind,
            startup_profile=session.startup_profile,
            **session_registry.LaunchInfo.of(session).as_kwargs(),
            started_at=session.started_at,
            updated_at=session.updated_at,
            output_updated_at=session.output_updated_at,
            context_tokens=session.context_tokens,
            context_window=session.context_window,
            turn_seq=session.turn_seq,
            excluded_candidates=session.excluded_candidates,
            model=session.model,
            effort=session.effort,
            engine=session.engine,
            fast_mode=session.fast_mode,
            codex_model_provider=session.codex_model_provider,
            codex_subscription_provider=session.codex_subscription_provider,
            codex_state_provider=session.codex_state_provider,
            claude_api_env_file=session.claude_api_env_file,
            gemini_connection=session.gemini_connection,
            claude_connection=session.claude_connection,
            claude_subscription_retry_at=session.claude_subscription_retry_at,
            confirmed_connection=session.confirmed_connection,
            claude_role=session.claude_role,
            status=session.status,
            agent_message=session.agent_message,
            last_action=session.last_action,
            error=session.error,
            finalized_at=session.finalized_at,
            result_delivered=session.result_delivered,
            retention_deadline=session.retention_deadline,
            result_contract_recovery_consumed=session.result_contract_recovery_consumed,
            context_deliveries=session.context_deliveries.snapshot(),
        )


@dataclasses.dataclass(frozen=True)
class RegistryResumeState(SessionResumeState):
    """別プロセスの共有登録から復元し、照会時に鮮度確認を要する再開状態。  pyfltr: allow-comment"""

    result_root_session_id: str | None = None
    result_owner_status_file: str = "root.json"


def fast_mode_fields(engine: str | None, fast_mode: object) -> dict[str, bool]:
    """Codexの既知の速度だけを公開し、旧形式と他engineの表示を保持する。"""
    return {"fast_mode": fast_mode} if engine == "codex" and isinstance(fast_mode, bool) else {}


def selected_candidate(session: SessionState | SessionResumeState) -> ModelCandidate | None:
    if session.model is None or session.effort is None:
        return None
    return session.engine, session.model, session.effort


def has_uncollected_result(session: SessionState | SessionResumeState, result_consumed: bool | None) -> bool:
    if session.finalized_at is None or session.result_delivered:
        return False
    return result_consumed is None or not result_consumed


def previous_result_payload(session: SessionState) -> dict[str, Any]:
    if session.result_delivered:
        return {}
    result: result_types.Message = {"status": session.status, "agent_message": session.agent_message}
    if nonempty_error(session.error):
        result["error"] = session.error
    return PreviousResult(with_result_next_action(dict(result), session.label), SessionResumeState.from_session(session))


def terminal_result_payload(session: SessionState | SessionResumeState) -> result_types.TerminalPayload:
    result: result_types.TerminalPayload = {
        "status": session.status,
        "agent_message": session.agent_message,
        "turn_seq": session.turn_seq,
        "finalized_at": session.finalized_at,
        "engine": session.engine,
        "model": session.model,
        "effort": session.effort,
        "model_type": session.model_type,
        "model_override_record": session.model_override_record,
    }
    if nonempty_error(session.error):
        result["error"] = redact_diagnostic_values(session.error)
    return result


NEW_INSTRUCTION: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar("new_instruction", default=None)


def initialize_turn(session: SessionState, *, reset_progress: bool = True, preserve_waits: bool = False) -> None:
    if NEW_INSTRUCTION.get() == (session.session_id, session.turn_seq):
        session.result_contract_recovery_consumed = False
    session.turn_id = ""
    session.status = "running"
    session.plan = []
    session.record_current_item_start(None)
    session.cancel_pending_effort_resume()
    session.commentary = ""
    session.diff_changed = False
    session.error = None
    session.agent_message = ""
    session.result_delivered = False
    session.protocol_warnings = []
    session.turn_start = turn_state.TurnStart.UNSENT
    session.codex_start_requested = False
    session.codex_reply_reconciled = False
    session.codex_reply_completion_scheduled = False
    session.interrupt_requested = False
    session.record_turn_running()
    if not preserve_waits:
        session.live_child_session_ids.clear()
        session.discard_child_completions(session.terminal_child_session_ids)
        session.claude_child_completion_tokens.clear()
        session.codex_terminal_subagent_thread_ids.clear()
        session.agents_wait_background_outputs.clear()
        session.child_tool_uses.clear()
    session.codex_self_message_observed = False
    session.pending_tool_uses.clear()
    session.last_action = ""
    session.clear_hold()
    session.finalized_at = None
    session.retention_deadline = None
    session.started_at = local_now()
    if reset_progress:
        session.reset_progress()
    session.touch()


def begin_reply(session: SessionState, *, preserve_waits: bool = False) -> None:
    session.turn_seq += 1
    initialize_turn(session, reset_progress=False, preserve_waits=preserve_waits)
    session.touch()

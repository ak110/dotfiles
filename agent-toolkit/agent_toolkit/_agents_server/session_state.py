from __future__ import annotations

import asyncio
import dataclasses
import pathlib
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from agent_toolkit._agents_server import api_credits, manager_types, result_types, state_publication, turn_state
from agent_toolkit._agents_server import state as contracts
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries
from agent_toolkit._agents_server.repeated_output import RepeatedLines
from agent_toolkit._agents_server.result_projection import action_detail, nonempty_error, progress_excerpt
from agent_toolkit._atk import claude_connection_plan
from agent_toolkit._common import agents_db, claude_usage_limit, payg_spending, session_registry, startup_features


@dataclasses.dataclass(frozen=True)
class StartRequest:
    prompt: str
    startup_document: pathlib.Path | None
    startup_inputs: Mapping[str, str] | None
    excluded_candidates: Mapping[contracts.ModelCandidate, str]
    payg_only_engines: frozenset[str]


@dataclasses.dataclass
class SessionState:
    session_id: str
    cwd: str
    model: str | None = None
    effort: str | None = None
    engine: str = "codex"
    fast_mode: bool | None = None
    codex_model_provider: str | None = None
    codex_subscription_provider: str | None = None
    codex_state_provider: str | None = None
    claude_api_env_file: str | None = None
    claude_credit_source: api_credits.CreditSource | None = dataclasses.field(default=None, repr=False)
    gemini_connection: str | None = None
    cli_prompt_digest: bytes | None = None
    claude_connection: str | None = None
    confirmed_connection: str | None = None
    claude_role: str | None = None
    claude_connection_diagnostics: tuple[str, ...] = ()
    claude_mcp_diagnostics: tuple[str, ...] = ()
    claude_blocks: dict[str, claude_connection_plan.Block] = dataclasses.field(default_factory=dict, repr=False)

    payg_turn: payg_spending.Turn | None = dataclasses.field(default=None, repr=False)

    model_type: str | None = None
    model_override_record: str | None = dataclasses.field(default_factory=contracts.MODEL_OVERRIDE_RECORD.get)
    launch_kind: contracts.LaunchKind = "delegate"
    startup_profile: startup_features.StartupProfile | None = dataclasses.field(default_factory=startup_features.requested)
    launch_preference: dict[str, Any] | None = None
    last_model_response_at: str | None = None
    preferred_codex_quota: dict[str, Any] | None = None
    reply_start_pending: bool = False
    label: str = ""
    prompt: str = ""
    explicit_role_model: bool | None = None
    task_role: str | None = None
    claude_quota_new_work: bool = False
    start_request: StartRequest | None = dataclasses.field(default=None, repr=False)
    unstarted_switch_attempted: bool = False
    unstarted_switch_excluded: dict[contracts.ModelCandidate, str] = dataclasses.field(default_factory=dict, repr=False)
    switched_from_candidates: list[manager_types.ExcludedCandidate] | None = dataclasses.field(default=None, repr=False)
    followup_prompts: tuple[str, ...] = ()
    usage_retry_since: float | None = None
    usage_retry_followups: int = 0
    final_responses: tuple[tuple[int, str], ...] = ()
    terminal_error: str | None = None
    effort_history: tuple[tuple[str, str, str, str], ...] = ()
    effort_levels: tuple[str, ...] = ()
    _effort_resume: turn_state.EffortResumePending | None = None
    auto_resume: turn_state.AutoResume | None = dataclasses.field(default=None, repr=False, compare=False)
    auto_resumed_turn: int | None = dataclasses.field(default=None, repr=False, compare=False)
    claude_applied_effort: str | None = None
    announced: bool = False

    created_at: str = dataclasses.field(default_factory=contracts.local_now)
    started_at: str = dataclasses.field(default_factory=contracts.local_now)
    excluded_candidates: frozenset[contracts.ModelCandidate] = dataclasses.field(default_factory=frozenset)
    turn_seq: int = 0
    turn_id: str = ""
    status: result_types.ResumeStatus = "running"
    plan: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    _active_item: contracts.ActiveItem | None = None
    commentary: str = ""
    diff_changed: bool = False
    error: Any = None
    agent_message: str = ""
    result_delivered: bool = False
    protocol_warnings: list[str] = dataclasses.field(default_factory=list)
    turn_start: turn_state.TurnStart = turn_state.TurnStart.UNSENT
    codex_start_requested: bool = False
    codex_reply_reconciled: bool = False
    codex_reply_completion_scheduled: bool = False
    codex_reply_start: turn_state.CodexReplyStart | None = dataclasses.field(default=None, repr=False)
    interrupt_requested: bool = False
    turn_end: turn_state.TurnEnd = turn_state.TurnEnd.IN_PROGRESS
    model_output_observed: bool = False
    model_output_turn_seq: int | None = dataclasses.field(default=None, kw_only=True, repr=False)
    payg_turn_output_observed: bool = dataclasses.field(default=False, repr=False)
    live_tasks: dict[str, contracts.LiveTask] = dataclasses.field(default_factory=dict)
    live_child_session_ids: set[str] = dataclasses.field(default_factory=set)
    terminal_child_session_ids: set[str] = dataclasses.field(default_factory=set)
    carried_child_session_ids: set[str] = dataclasses.field(default_factory=set, repr=False)
    observed_child_start_ids: set[str] = dataclasses.field(default_factory=set, repr=False)
    claude_child_completion_tokens: dict[str, str] = dataclasses.field(default_factory=dict)
    claude_child_resume_retry_turn: int | None = None
    child_reader: Callable[[object], agents_db.Children] | None = dataclasses.field(default=None, repr=False, compare=False)
    _children: agents_db.Children = dataclasses.field(default_factory=agents_db.Children, repr=False, compare=False)

    agents_wait_background_outputs: set[str] = dataclasses.field(default_factory=set)
    agents_wait_tool_uses: set[str] = dataclasses.field(default_factory=set, repr=False)
    child_tool_uses: dict[str, tuple[str, dict[str, Any]]] = dataclasses.field(default_factory=dict, repr=False)
    # `child_tool_uses`は`agents_server`のツール呼び出しの引数を孫セッション追跡のために保持する別の責務を持つため
    # 統合しない。 pyfltr: allow-comment(判断の理由)
    pending_tool_uses: dict[str, tuple[str, str, str]] = dataclasses.field(default_factory=dict, repr=False)

    last_action: str = ""
    hold: turn_state.ResultHold | None = None
    cli_turn_state: str | None = None
    cli_idle_followups: int = 0

    cli_turn_state_fallback_logged: bool = False
    result_contract_recovery_consumed: bool = False
    repeated_lines: RepeatedLines = dataclasses.field(default_factory=RepeatedLines, repr=False, compare=False)
    repeated_output_resumed: bool = False

    availability_checked: bool = False
    start_outcome_deadline: float | None = dataclasses.field(default=None, repr=False)

    _overload_retry: contracts.RetryChain | None = None
    usage_limit: claude_usage_limit.UsageLimitState | None = None
    _usage_limit_retry: contracts.RetryChain | None = None
    finalized_at: str | None = None
    updated_at: str = dataclasses.field(default_factory=contracts.local_now)
    output_updated_at: str | None = None
    api_error: dict[str, Any] | None = None

    context_tokens: int | float | None = None
    context_window: int | float | None = None
    turn_control_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock, repr=False)
    _progress_text: str = dataclasses.field(default="", repr=False)
    progress_items: dict[str, str] = dataclasses.field(default_factory=dict, repr=False)
    compaction_started_at_ms: dict[str, int] = dataclasses.field(default_factory=dict, repr=False)
    context_deliveries: ContextDeliveries = dataclasses.field(default_factory=ContextDeliveries, repr=False, compare=False)
    codex_subagent_thread_ids: set[str] = dataclasses.field(default_factory=set, repr=False)

    codex_live_subagent_thread_ids: set[str] = dataclasses.field(default_factory=set, repr=False)
    codex_terminal_subagent_thread_ids: set[str] = dataclasses.field(default_factory=set, repr=False)

    codex_subagent_activity_ids: set[tuple[str, str, str, str]] = dataclasses.field(default_factory=set, repr=False)
    codex_self_message_observed: bool = False
    codex_self_message_repair_consumed: bool = False
    launcher_session_id: str | None = dataclasses.field(default=None, repr=False)
    executor_process: session_registry.ProcessIdentity | None = dataclasses.field(default=None, repr=False)

    _terminal_notified: bool = dataclasses.field(default=False, repr=False)

    @property
    def needs_codex_self_message_repair(self) -> bool:
        return self.codex_self_message_observed and not self.codex_self_message_repair_consumed

    def hold_result(self, hold: turn_state.ResultHold) -> None:
        self.hold = hold

    @property
    def children(self) -> agents_db.Children:
        if self.child_reader is None:
            return agents_db.Children(frozenset(self.live_child_session_ids), frozenset(self.terminal_child_session_ids))
        return self._children

    def read_children(self, message: object = None) -> agents_db.Children:
        if self.child_reader is not None:
            if message is None:
                message = self.agent_message if self.pending_result is None else self.pending_result.get("agent_message")
            self._children = self.child_reader(message)
        return self.children

    def record_child_activity(self, child: str) -> None:
        self.observed_child_start_ids.add(child)
        self.live_child_session_ids.add(child)
        self.terminal_child_session_ids.discard(child)
        if self.engine == "claude":
            self.claude_child_completion_tokens[child] = uuid.uuid4().hex

    def record_child_completion(self, child: str) -> None:
        if self.engine == "claude" and child not in self.claude_child_completion_tokens:
            self.claude_child_completion_tokens[child] = uuid.uuid4().hex
        self.terminal_child_session_ids.add(child)

    def discard_child_completions(self, children: Iterable[str]) -> None:
        for child in tuple(children):
            self.terminal_child_session_ids.discard(child)
            self.claude_child_completion_tokens.pop(child, None)

    def clear_hold(self) -> None:
        self.hold = None

    def set_background_deadline(self, deadline: float | None) -> None:
        if isinstance(self.hold, turn_state.BackgroundWait):
            self.hold = dataclasses.replace(self.hold, deadline=deadline)

    @property
    def awaiting_auto_resume(self) -> bool:
        return self.hold is not None

    @property
    def pending_result(self) -> dict[str, Any] | None:
        return self.hold.result if self.hold is not None else None

    @property
    def auto_resume_deadline(self) -> float | None:
        return self.hold.deadline if isinstance(self.hold, turn_state.BackgroundWait) else None

    @property
    def candidate_settled(self) -> bool:
        """偽の間に断られたら、保留せずに失敗を返し、起動側が次の候補へ進む。 pyfltr: allow-comment(判断の理由)"""
        return self.availability_checked or self.turn_seq > 1

    @property
    def overload_resume_at(self) -> float | None:
        return self.hold.resume_at if isinstance(self.hold, turn_state.OverloadWait) else None

    @property
    def usage_limit_resume_at(self) -> float | None:
        return self.hold.resume_at if isinstance(self.hold, turn_state.UsageLimitWait) else None

    @property
    def claude_api_resume_pending(self) -> bool:
        return isinstance(self.hold, turn_state.ClaudeConnectionWait)

    @property
    def result_contract_recovery_pending(self) -> bool:
        return isinstance(self.hold, turn_state.ResultContractWait)

    @property
    def result_contract_recovery_reason(self) -> str | None:
        return self.hold.reason if isinstance(self.hold, turn_state.ResultContractWait) else None

    @property
    def turn_start_sent(self) -> bool:
        return self.turn_start in {turn_state.TurnStart.SENT, turn_state.TurnStart.STARTED, turn_state.TurnStart.AMBIGUOUS}

    @property
    def turn_start_ambiguous(self) -> bool:
        return self.turn_start is turn_state.TurnStart.AMBIGUOUS

    def codex_turn_start_fields(self) -> result_types.TurnStartProjection:
        if self.engine != "codex":
            return {}
        pending = self.reply_start_pending and not self.turn_start_ambiguous
        if not pending and not self.turn_start_ambiguous:
            return {}
        fields: result_types.TurnStartFields = {
            "turn_start": "pending" if pending else "ambiguous",
            "turn_id_known": not pending and bool(self.turn_id),
        }
        return {**fields}

    def record_turn_sent(self) -> None:
        if self.turn_start is turn_state.TurnStart.UNSENT:
            self.turn_start = turn_state.TurnStart.SENT

    def record_turn_started(self, turn_id: str | None = None) -> None:
        if turn_id is not None:
            self.turn_id = turn_id
        self.turn_start = turn_state.TurnStart.STARTED

    def record_turn_ambiguous(self) -> None:
        if self.turn_start is not turn_state.TurnStart.STARTED:
            self.turn_start = turn_state.TurnStart.AMBIGUOUS

    def record_turn_rejected(self) -> None:
        self.turn_start = turn_state.TurnStart.REJECTED

    def begin_payg_turn(self, turn: payg_spending.Turn) -> None:
        if self.payg_turn is not None and self.payg_turn.request != turn.request:
            payg_spending.default().end(self.payg_turn, "finished", session_id=self.session_id)
        self.payg_turn = turn
        self.payg_turn_output_observed = False

    @property
    def current_turn_output_observed(self) -> bool:
        return self.model_output_turn_seq == self.turn_seq

    def observe_model_output(self) -> None:
        self.model_output_observed = True
        self.model_output_turn_seq = self.turn_seq
        self.payg_turn_output_observed = True

    def record_turn_completed(self) -> None:
        if self.payg_turn is not None:
            failed = self.status == "failed" and not self.payg_turn_output_observed
            payg_spending.default().end(self.payg_turn, "failed" if failed else "finished", session_id=self.session_id)
            self.payg_turn = None
        self.turn_end = turn_state.TurnEnd.COMPLETED
        if self.turn_start is turn_state.TurnStart.AMBIGUOUS:
            self.turn_start = turn_state.TurnStart.STARTED

    def record_turn_running(self) -> None:
        self.turn_end = turn_state.TurnEnd.IN_PROGRESS

    def record_failure_pending_completion(self) -> None:
        self.turn_end = turn_state.TurnEnd.FAILURE_PENDING

    @property
    def turn_completed(self) -> bool:
        return self.turn_end is turn_state.TurnEnd.COMPLETED

    @property
    def failure_pending_completion(self) -> bool:
        return self.turn_end is turn_state.TurnEnd.FAILURE_PENDING

    @property
    def terminal(self) -> bool:
        return self.status in contracts.TERMINAL_STATUSES

    @property
    def has_started_work(self) -> bool:
        return bool(self.agent_message) or self.has_work_beyond_message

    @property
    def has_work_beyond_message(self) -> bool:
        return bool(
            self.model_output_observed
            or self.turn_seq > 1
            or self.diff_changed
            or self.plan
            or self.followup_prompts
            or self.live_tasks
            or self.children.working
            or self.children.ended
            or self.pending_tool_uses
            or self.codex_subagent_thread_ids
        )

    @property
    def phase(self) -> turn_state.TurnPhase:
        if not self.terminal:
            return turn_state.TurnPhase.RUNNING
        if self.awaiting_auto_resume or self.unstarted_auto_resume is not None:
            return turn_state.TurnPhase.AUTO_RESUMING
        if self.turn_start_ambiguous:
            return turn_state.TurnPhase.START_UNCONFIRMED
        if self.effort_resume_turn == self.turn_seq:
            return turn_state.TurnPhase.EFFORT_RESUMING
        return turn_state.TurnPhase.ENDED if self.turn_completed else turn_state.TurnPhase.UNCLOSED

    @property
    def unstarted_auto_resume(self) -> turn_state.AutoResume | None:
        resume = self.auto_resume
        return resume if resume is not None and resume.turn_seq == self.turn_seq else None

    @property
    def result_available(self) -> bool:
        return self.phase is turn_state.TurnPhase.ENDED

    @property
    def progress(self) -> str:
        return progress_excerpt(self._progress_text)

    def set_progress(self, text: str) -> None:
        from agent_toolkit._agents_server import result_contract

        self._progress_text = text
        if text.strip():
            self.output_updated_at = contracts.local_now()
            target = result_contract.wait_statement_target(text)
            if self.repeated_lines.repeating:
                self.last_action = f"同じ行の繰り返し: {progress_excerpt(self.repeated_lines.line)}"
            elif target and result_contract.is_session_wait_statement(self, text):
                self.last_action = f"待機中: {progress_excerpt(target)}"
            else:
                self.last_action = progress_excerpt(text)
        self.touch()

    @property
    def effort_resume_turn(self) -> int | None:
        return self._effort_resume.turn_seq if self._effort_resume is not None else None

    def reserve_effort_resume(self, turn_seq: int) -> None:
        self._effort_resume = turn_state.EffortResumePending(turn_seq)

    def cancel_pending_effort_resume(self) -> None:
        self._effort_resume = None

    def begin_effort_resume(self) -> bool:
        requested_turn = self.effort_resume_turn
        if requested_turn is None:
            return False
        if requested_turn != self.turn_seq or self.interrupt_requested:
            self.cancel_pending_effort_resume()
            return False
        if not self.terminal or not self.turn_completed:
            return False
        self.cancel_pending_effort_resume()
        return True

    @property
    def overload_resume_count(self) -> int:
        return self._overload_retry.count if self._overload_retry is not None else 0

    @property
    def overload_first_at(self) -> str | None:
        return self._overload_retry.first_at if self._overload_retry is not None else None

    def advance_overload_retry(self) -> None:
        self._overload_retry = contracts.RetryChain.advance(self._overload_retry)

    def reset_overload_retry(self) -> None:
        self._overload_retry = None

    @property
    def usage_limit_wait_count(self) -> int:
        return self._usage_limit_retry.count if self._usage_limit_retry is not None else 0

    @property
    def usage_limit_first_at(self) -> str | None:
        return self._usage_limit_retry.first_at if self._usage_limit_retry is not None else None

    def advance_usage_limit_retry(self) -> None:
        self._usage_limit_retry = contracts.RetryChain.advance(self._usage_limit_retry)

    def reset_usage_limit_retry(self) -> None:
        self._usage_limit_retry = None

    def record_tool_use_start(self, tool_use_id: str, tool_name: str, tool_input: Any = None) -> None:
        detail = action_detail(tool_input)
        self.pending_tool_uses[tool_use_id] = (tool_name, contracts.local_now(), detail)
        self.last_action = f"{tool_name}: {detail}" if detail else tool_name

    def record_tool_use_end(self, tool_use_id: str) -> None:
        self.pending_tool_uses.pop(tool_use_id, None)

    @property
    def current_item(self) -> dict[str, Any] | None:
        return self._active_item.item if self._active_item is not None else None

    def record_current_item_start(self, item: dict[str, Any] | None) -> None:
        self._active_item = contracts.ActiveItem(item, contracts.local_now()) if item is not None else None
        if item is None:
            return
        item_type = item.get("type")
        if isinstance(item_type, str) and item_type:
            detail = action_detail(item, exclude=("type", "id"))
            self.last_action = f"{item_type}: {detail}" if detail else item_type

    def reset_progress(self) -> None:
        self._progress_text = ""
        self.progress_items.clear()
        self.output_updated_at = None
        self.api_error = None

    def record_api_error(
        self, error_type: str, http_status: int | None, *, retry_at: str | None = None, attempt: int | None = None
    ) -> None:
        previous = self.api_error or {}
        self.api_error = {
            "type": error_type,
            "http_status": http_status,
            "first_at": previous.get("first_at", contracts.local_now()),
            "count": attempt if attempt is not None else previous.get("count", 0) + 1,
        }
        if retry_at is not None:
            self.api_error["retry_at"] = retry_at
        state_publication.notify_touch_listeners(self)

    def attach_executor(self, pid: int | None) -> None:
        state_publication.attach_executor(self, pid)

    async def attach_executor_async(self, pid: int | None) -> None:
        await state_publication.attach_executor_async(self, pid)

    def touch(self) -> None:
        pending = self.pending_result
        model_result = self.agent_message if self.result_available else pending.get("agent_message") if pending else None
        if model_result and (not self.final_responses or self.final_responses[-1][0] != self.turn_seq):
            self.last_model_response_at = contracts.local_now()
        state_publication.touch(self)

    def public_status(self, *, include_result: bool = False) -> result_types.PublicStatus:
        result: result_types.PublicStatus = {"status": self.status}
        if self.status == "running":
            result["progress"] = self.progress
        if include_result and self.result_available:
            result["agent_message"] = self.agent_message
            result.update(engine=self.engine, model=self.model, effort=self.effort, model_type=self.model_type)
            if nonempty_error(self.error):
                result["error"] = self.error
        return result

    def previous_result(self) -> dict[str, Any]:
        return contracts.previous_result_payload(self)


@dataclasses.dataclass
class PaygBinding:
    """呼び出し元が待機をやめても、所有タスクは受け取った要求を送りうるため、受け取った後の取り消しは所有タスク
    だけが行う。 pyfltr: allow-comment(判断の理由)
    """

    turn: payg_spending.Turn
    session: SessionState | None = None
    owned: bool = False
    released: bool = False

    def bind(self, session: SessionState) -> None:
        session.begin_payg_turn(self.turn)
        self.session = session

    def unbind(self) -> None:
        if self.session is not None and self.session.payg_turn is self.turn:
            self.session.payg_turn = None
        self.session = None

    def release_unbound(self) -> None:
        if self.session is None and not self.released:
            self.released = True
            payg_spending.default().end(self.turn, "launch_failed")

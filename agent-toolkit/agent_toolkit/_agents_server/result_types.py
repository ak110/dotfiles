from __future__ import annotations

from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from agent_toolkit._common.status_reader import EndStatus

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager_types import ExcludedCandidate
    from agent_toolkit._common import quota_failure, session_registry, startup_features
    from agent_toolkit._common.process_identity import ProcessPayload
    from agent_toolkit._common.runtime_identity import PublicIdentity
    from agent_toolkit._common.task_documents import LaunchKind

type SessionStatus = Literal["starting", "running"] | EndStatus
type ResumeStatus = SessionStatus | Literal[""]
type ListedStatus = ResumeStatus | Literal["expired"]
type ResultState = Literal["unpublished", "published", "consumed", "unreadable"]


class Candidate(TypedDict):
    engine: str
    model: str
    effort: str
    reason: str
    session_id: NotRequired[str]
    resets_at: NotRequired[str]


class LaunchIdentity(TypedDict):
    engine: str
    model: str | None
    effort: str | None
    source: Literal["launch_candidate"]


class Message(TypedDict):
    status: ResumeStatus
    agent_message: str
    error: NotRequired[object]


class TerminalPayload(Message):
    turn_seq: int
    finalized_at: str | None
    engine: str
    model: str | None
    effort: str | None
    model_type: str | None
    model_override_record: str | None


class PublicStatus(TypedDict):
    status: ListedStatus
    progress: NotRequired[str]
    agent_message: NotRequired[str]
    engine: NotRequired[str]
    model: NotRequired[str | None]
    effort: NotRequired[str | None]
    model_type: NotRequired[str | None]
    error: NotRequired[object]
    launch_identity: NotRequired[LaunchIdentity]
    observed_identity: NotRequired[PublicIdentity | None]
    excluded_candidates: NotRequired[list[ExcludedCandidate]]
    elapsed_seconds: NotRequired[int]


class TurnStartFields(TypedDict):
    turn_start: Literal["pending", "ambiguous"]
    turn_id_known: bool


class TurnStartProjection(TypedDict, total=False):
    turn_start: Literal["pending", "ambiguous"]
    turn_id_known: bool


class RetainedSession(TypedDict):
    session_id: str
    turn_seq: int
    finalized_at: str | None
    cwd: str
    engine: str
    model: str | None
    effort: str | None
    launch_preference: NotRequired[dict[str, object]]
    fast_mode: NotRequired[bool]
    connection: NotRequired[session_registry.ConnectionLabel]
    model_type: str | None
    launch_kind: LaunchKind
    prompt: str
    status: ResumeStatus
    label: str
    created_at: str | None
    started_at: str | None
    updated_at: str | None
    output_updated_at: str | None
    context_tokens: NotRequired[int | float]
    context_window: NotRequired[int | float]
    quota_failure: NotRequired[quota_failure.PublicFailure | quota_failure.Authentication]
    error: NotRequired[object]


class StoredResult(TerminalPayload):
    owner_status_file: str
    session: RetainedSession


class SessionRow(RetainedSession, TurnStartProjection):
    progress: str
    last_action: str
    api_error: NotRequired[dict[str, object]]
    claude_usage_limit_waiting: NotRequired[Literal[True]]
    result_held: NotRequired[Literal[True]]


class Projection(TypedDict):
    version: Literal[1]
    host_session_id: str | None
    heartbeat_at: str
    updated_at: str
    writer_process: ProcessPayload | None
    sessions: list[SessionRow]
    aggregate_projection: NotRequired[Literal[True]]


class Registration(TypedDict):
    state: session_registry.PublicationState
    engine: str
    cwd: str
    model: str | None
    effort: str | None
    fast_mode: bool | None
    codex_model_provider: str | None
    codex_subscription_provider: str | None
    codex_state_provider: str | None
    claude_api_env_file: str | None
    gemini_connection: str | None
    claude_connection: str | None
    confirmed_connection: str | None
    claude_role: str | None
    model_type: str | None
    model_override_record: str | None
    launch_kind: LaunchKind
    startup_profile: startup_features.StartupProfile | None
    turn_seq: int
    launch_info: session_registry.LaunchInfo
    result_contract_recovery_consumed: bool
    started_at: str
    session_updated_at: str | None
    turn_id: str | None
    processes: tuple[session_registry.ProcessIdentity, ...]
    owner_root_session_id: str | None
    launcher_session_id: str | None
    start_observation: str | None

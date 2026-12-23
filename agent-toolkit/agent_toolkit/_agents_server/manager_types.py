from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server import engine_types
from agent_toolkit._common.agents_server_tools import StartMode
from agent_toolkit._common.process_identity import ProcessPayload
from agent_toolkit._common.startup_features import StartupProfile
from agent_toolkit._common.task_documents import LaunchKind

if TYPE_CHECKING:
    from agent_toolkit._agents_server.responses import PublicSession

type Status = Literal["starting", "running", "completed", "failed", "interrupted"]
type ResultStatus = Status | Literal["expired"]
type HandoffReason = Literal["preferred_recovered", "cache_elapsed_or_unknown", "new_assignment"]


class ConditionalInputs(TypedDict):
    when: dict[str, str]
    inputs: tuple[str, ...]


class Continuation(TypedDict):
    instruction: str
    required_inputs: tuple[str, ...]
    optional_inputs: tuple[str, ...]


class InputContract(TypedDict):
    path: str
    section: str


class TaskInputs(TypedDict):
    role: str
    required_inputs: tuple[str, ...]
    optional_inputs: tuple[str, ...]
    required_inputs_when: list[ConditionalInputs]
    continuations: list[Continuation]
    input_contracts: list[InputContract]


class Unresolved(TypedDict):
    status: Literal["unresolved"]


class Missing(TypedDict):
    launcher_session_id: str
    status: Literal["missing"]


class Unreadable(TypedDict):
    launcher_session_id: str
    status: Literal["unreadable"]
    reason: str


class Ambiguous(TypedDict):
    launcher_session_id: str
    record_engine: str
    status: Literal["ambiguous"]
    record_candidates: list[str]


class Resolved(TypedDict):
    launcher_session_id: str
    record_engine: str
    status: Literal["resolved"]
    record_path: str


type LauncherRecord = Unresolved | Missing | Unreadable | Ambiguous | Resolved


class WaitingTicket(TypedDict):
    pid: int
    host_session_id: str | None
    agent_id: str | None
    requested_at: float
    new: bool
    """担当を増やす起動。追送・再開・交代では偽。  pyfltr: allow-comment"""
    load_wait: NotRequired[bool]
    """直前の判定で、人数の上限でなくホストの負荷だけを理由に待った。  pyfltr: allow-comment"""


class AdmittedTicket(TypedDict):
    pid: int
    host_session_id: str | None
    agent_id: str | None
    admitted_at: float


class Empty(TypedDict, closed=True):
    pass


class AdmissionWait(TypedDict):
    admission_wait_seconds: float
    admission_limit: str


class NewLaunch(TypedDict):
    startup_profile: NotRequired[StartupProfile | None]
    mode: StartMode
    cwd: str
    label: str | None
    subagent_md_path: NotRequired[str | None]


class Handoff(TypedDict):
    mode: Literal["handoff"]
    cwd: str
    label: str | None
    handoff_from: str
    subagent_md_path: NotRequired[str]


type Launch = NewLaunch | Handoff


class ExcludedCandidate(TypedDict):
    engine: str
    model: str | None
    effort: str | None
    reason: str
    resets_at: NotRequired[str]
    session_id: NotRequired[str]


type PreferenceReason = Literal["preferred", "unknown", "usage_limit", "unavailable"]


class LaunchPreference(TypedDict):
    preferred: dict[str, str]
    reason: PreferenceReason


class StartFields(TypedDict):
    session_id: str
    status: Status
    engine: str
    model_type: str | None
    model: str | None
    effort: str | None
    launch_preference: NotRequired[LaunchPreference]
    fast_mode: NotRequired[bool]
    warnings: NotRequired[list[str | dict[str, str]]]
    excluded_candidates: NotRequired[list[ExcludedCandidate]]
    root_session_id: NotRequired[str]
    persistence_warnings: NotRequired[list[dict[str, str]]]
    admission_wait_seconds: NotRequired[float]
    admission_limit: NotRequired[str]


class Started(StartFields):
    label: str


class HandoffStarted(Started):
    cwd: str


class HandoffFailed(TypedDict):
    status: Literal["failed"]
    excluded_candidates: list[ExcludedCandidate]
    reason: NotRequired[str]


type HandoffOutcome = HandoffStarted | HandoffFailed


def published(response: HandoffOutcome) -> TypeGuard[HandoffStarted]:
    return response["status"] in {"running", "completed"}


class HandoffRequired(TypedDict):
    delivery: Literal["reply_handoff_required"]
    label: str
    handoff_from: str
    handoff_record_only: Literal[True]
    handoff_reason: HandoffReason


type BackendReply = engine_types.DeliveryResult


class Delivered(TypedDict):
    delivery: Literal["reply_started", "reply_failed", "reply_duplicate", "reply_ambiguous", "steered", "queued"]
    label: str | None
    delivery_evidence: NotRequired[dict[str, str]]
    error: NotRequired[object]
    previous_result: NotRequired[Mapping[str, object] | None]
    root_session_id: NotRequired[str]
    warnings: NotRequired[list[dict[str, str]]]


class StoppedResult(TypedDict):
    elapsed_seconds: NotRequired[int]
    progress: NotRequired[str]
    status: Literal["completed", "failed", "interrupted"]
    agent_message: str


class Expired(TypedDict):
    status: Literal["expired"]


class ResultState(TypedDict):
    status: ResultStatus
    progress: NotRequired[str]
    elapsed_seconds: NotRequired[int]
    agent_message: NotRequired[str]


class Kill(ResultState):
    kill_requested: bool
    stop_skipped_reason: NotRequired[str]
    next_action: NotRequired[str]
    stopped_processes: NotRequired[list[ProcessPayload]]
    error: NotRequired[object]


class Preflight(TypedDict):
    ready: bool


class Listed(TypedDict):
    status: ResultStatus
    turn_seq: int


class UserMessage(TypedDict):
    message: str
    kind: NotRequired[str]
    tool_use_id: NotRequired[str]
    misdetection_checks: NotRequired[list[str]]


class RuntimeChanges(TypedDict):
    targets: list[str]


class Compact(TypedDict):
    resume: NotRequired[bool]


class WaitEvent(ResultState):
    session_id: str


class SessionList(TypedDict):
    sessions: list[PublicSession]
    omitted: NotRequired[int]
    root_session_id: NotRequired[str]


class SessionDetails(TypedDict):
    session_id: str
    status: ResultStatus
    launch_kind: LaunchKind
    model_type: str | None
    model_override_record: str | None
    label: str
    prompt: str
    cwd: str
    result_available: bool
    queried_server_instance: str | None
    owner_server_instance: str | None
    launch_preference: NotRequired[object]

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, Never, NotRequired, ReadOnly, TypedDict

if TYPE_CHECKING:
    from agent_toolkit._agents_server.state_resume import PreviousResult
    from agent_toolkit._agents_server.turn_state import CodexReplyStart
    from agent_toolkit._common.status_reader import EndStatus

type QuotaWindow = Literal["five_hour", "seven_day"]


class QuotaOrigin(TypedDict):
    provider: str
    account: str
    contract: str
    weekly_id: str
    resets_at: float
    observed_at: float
    limit_type: ReadOnly[NotRequired[QuotaWindow]]


class CurrentQuotaOrigin(QuotaOrigin):
    limit_type: QuotaWindow


class _Server(TypedDict):
    command: Literal["uv"]
    args: list[str]
    env: dict[str, str]
    env_vars: list[str]
    default_tools_approval_mode: Literal["approve"]


class _Servers(TypedDict):
    agents_server: _Server


class ServerConfig(TypedDict):
    mcp_servers: _Servers


class _ContextManagement(TypedDict):
    experimental_mode: Literal[False]


class _Features(TypedDict):
    context_management: _ContextManagement
    plugins: NotRequired[Literal[False]]
    hooks: NotRequired[Literal[True]]


class _HookGroup(TypedDict):
    matcher: Literal["Bash"]
    hooks: list[dict[str, Any]]


class ExploreHooks(TypedDict):
    PostToolUse: list[_HookGroup]


class ThreadConfig(TypedDict):
    bypass_hook_trust: Literal[True]
    features: _Features
    mcp_servers: NotRequired[_Servers]
    project_doc_max_bytes: NotRequired[Literal[0]]
    hooks: NotRequired[ExploreHooks]


class Instructions(TypedDict):
    baseInstructions: str
    developerInstructions: NotRequired[str]


class StartParams(TypedDict):
    cwd: str
    approvalPolicy: Literal["never"]
    sandbox: Literal["danger-full-access"]
    model: NotRequired[str]


class _TextInput(TypedDict):
    type: Literal["text"]
    text: str


class _SandboxPolicy(TypedDict):
    type: Literal["dangerFullAccess"]


class TurnParams(TypedDict):
    threadId: str
    input: list[_TextInput]
    cwd: str
    approvalPolicy: Literal["never"]
    sandboxPolicy: _SandboxPolicy
    model: NotRequired[str]
    effort: NotRequired[str]
    clientUserMessageId: NotRequired[str]


class ResumeParams(TypedDict):
    threadId: str
    cwd: NotRequired[str]
    approvalPolicy: NotRequired[Literal["never"]]
    sandbox: NotRequired[Literal["danger-full-access"]]
    model: NotRequired[str]
    modelProvider: NotRequired[str]
    config: NotRequired[ThreadConfig]
    baseInstructions: NotRequired[str]
    developerInstructions: NotRequired[str]


class _Thread(TypedDict):
    id: str


class StartedThread(TypedDict):
    thread: _Thread
    modelProvider: NotRequired[str]


class ObservedTurn(TypedDict):
    id: str
    status: str
    items: list[object]


type LateReply = tuple[CodexReplyStart, Callable[[], Awaitable[ObservedTurn | None]]]
type SteerOutcome = Literal["completed", "client_failure", "turn_changed", "timeout"]
type ReplyDelivery = Literal["reply_started", "reply_failed", "reply_ambiguous"]
type CapturedResult = PreviousResult | dict[str, Never]


class ReplyStatus(TypedDict):
    status: Literal["starting", "running"] | EndStatus
    progress: NotRequired[str]
    error: NotRequired[Any]


type ReplyStart = (
    tuple[Literal["reply_started", "reply_ambiguous"], ReplyStatus, None]
    | tuple[Literal["reply_failed"], ReplyStatus, BaseException | None]
)


class Steered(ReplyStatus):
    delivery: Literal["steered"]


class ReplyResult(ReplyStatus):
    delivery: ReplyDelivery
    previous_result: CapturedResult


type SendResult = Steered | ReplyResult

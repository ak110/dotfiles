from collections.abc import Mapping
from typing import Literal, ReadOnly, TypedDict

from agent_toolkit._common.status_reader import EndStatus


class TurnResult(TypedDict):
    status: EndStatus
    agent_message: str
    error: object


type ReplyDelivery = Literal["reply_started", "reply_failed", "reply_ambiguous"]


class ReplyResult(TypedDict):
    delivery: ReadOnly[ReplyDelivery]
    previous_result: ReadOnly[Mapping[str, object] | None]


class CliReply(TypedDict):
    delivery: ReadOnly[Literal["reply_started", "queued"]]
    previous_result: ReadOnly[Mapping[str, object]]


class Steered(TypedDict):
    delivery: ReadOnly[Literal["steered"]]


type DeliveryResult = ReplyResult | CliReply | Steered


def claude_session_role(model_type: str | None) -> Literal["orchestrator", "delegate"]:
    return "orchestrator" if model_type == "cli" else "delegate"


def claude_connection_role(model_type: str | None) -> Literal["cli", "orchestrate", "delegate"]:
    return "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"

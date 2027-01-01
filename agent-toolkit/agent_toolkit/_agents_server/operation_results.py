"""`atk`の起動を遅くしないため、MCPのSDKを読み込まない。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any, Self

from agent_toolkit._agents_server.session_errors import (
    FULL_STAGE,
    START_FAILURE_KEY,
    START_NOT_CREATED_EXCEPTION_KEY,
    START_NOT_CREATED_KEY,
    START_NOT_CREATED_NEXT_ACTION_KEY,
    CandidatesQuotaExhausted,
    OpeningTimeout,
    StartInputError,
    start_failure,
    start_not_created_evidence,
    stated_next_action,
)
from agent_toolkit._agents_server.tool_call_metrics import Result
from agent_toolkit._common.next_action import LaunchInputError, with_next_action
from agent_toolkit._common.rejection import Check


class OperationText(Exception):
    pass


def _stated_refusal(reason: str) -> Result | None:
    if Check.MISTAKE in reason:
        return "invalid_input"
    return "authorization_denied" if any(check in reason for check in Check) else None


def failure_result(error: BaseException) -> Result:
    """断った理由の区分は、担当のプロセスからの応答でも文面に残る。型は応答で失われるため、判定を型だけに頼らない。
    pyfltr: allow-comment(判断の理由)
    """
    if isinstance(error, PermissionError) or isinstance(error.__cause__, PermissionError):
        return "authorization_denied"
    if isinstance(error, CandidatesQuotaExhausted) or (start_failure(error) or {}).get("kind") == "quota_exhausted":
        return "quota_exhausted"
    if (evidence := start_not_created_evidence(error)) is not None and evidence[0] == FULL_STAGE:
        return "full"
    if isinstance(error, (LaunchInputError, StartInputError)):
        return "invalid_input"
    return _stated_refusal(str(error)) or "unexpected_error"


@dataclasses.dataclass(frozen=True, slots=True)
class OperationRequest:
    name: str
    arguments: Mapping[str, Any]


@dataclasses.dataclass(frozen=True, slots=True)
class OperationResult:
    value: dict[str, Any] | None
    error: str | None = None
    failure: Result = "unexpected_error"

    @property
    def result(self) -> Result:
        return self.failure if self.is_error else "success"

    @property
    def is_error(self) -> bool:
        return self.error is not None

    @property
    def text(self) -> str:
        return self.error if self.error is not None else json.dumps(self.value, ensure_ascii=False, indent=2)

    @classmethod
    def refused(cls, text: str, error: BaseException) -> Self:
        if "次の操作:" not in text:
            text = with_next_action(text, "`atk agents <操作> --help`で引数の受理形式を確かめて再発行する")
        detail: dict[str, Any] = {}
        if isinstance(error, OpeningTimeout):
            detail["pending_start_id"] = error.agent_id
        if (failure := start_failure(error)) is not None:
            detail[START_FAILURE_KEY] = failure
        if (evidence := start_not_created_evidence(error)) is not None:
            stage, exception_name = evidence
            detail[START_NOT_CREATED_KEY] = stage
            detail[START_NOT_CREATED_EXCEPTION_KEY] = exception_name
            if (next_action := stated_next_action(error)) is not None:
                detail[START_NOT_CREATED_NEXT_ACTION_KEY] = next_action
        return cls(detail or None, text, failure_result(error))

    @classmethod
    def from_old_service(cls, payload: Mapping[str, Any]) -> Self:
        text = "\n".join(item["text"] for item in payload.get("content", ()) if item.get("type") == "text")
        if payload.get("isError"):
            return cls(None, text, _stated_refusal(text) or "unexpected_error")
        value = payload.get("structuredContent")
        return cls(value if isinstance(value, dict) else json.loads(text))

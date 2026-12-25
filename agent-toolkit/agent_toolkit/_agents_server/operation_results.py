"""`atk`の起動を遅くしないため、MCPのSDKを読み込まない。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any, Self

from agent_toolkit._agents_server.session_errors import (
    START_FAILURE_KEY,
    START_NOT_CREATED_EXCEPTION_KEY,
    START_NOT_CREATED_KEY,
    START_NOT_CREATED_NEXT_ACTION_KEY,
    start_failure,
    start_not_created_evidence,
    stated_next_action,
)
from agent_toolkit._common.next_action import with_next_action


class OperationText(Exception):
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class OperationRequest:
    name: str
    arguments: Mapping[str, Any]


@dataclasses.dataclass(frozen=True, slots=True)
class OperationResult:
    value: dict[str, Any] | None
    error: str | None = None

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
        if (failure := start_failure(error)) is not None:
            detail[START_FAILURE_KEY] = failure
        if (evidence := start_not_created_evidence(error)) is not None:
            stage, exception_name = evidence
            detail[START_NOT_CREATED_KEY] = stage
            detail[START_NOT_CREATED_EXCEPTION_KEY] = exception_name
            if (next_action := stated_next_action(error)) is not None:
                detail[START_NOT_CREATED_NEXT_ACTION_KEY] = next_action
        return cls(detail or None, text)

    @classmethod
    def from_old_service(cls, payload: Mapping[str, Any]) -> Self:
        text = "\n".join(item["text"] for item in payload.get("content", ()) if item.get("type") == "text")
        if payload.get("isError"):
            return cls(None, text)
        value = payload.get("structuredContent")
        return cls(value if isinstance(value, dict) else json.loads(text))

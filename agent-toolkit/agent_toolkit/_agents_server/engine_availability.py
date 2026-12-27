from __future__ import annotations

import contextlib
import datetime
import json
import re
from collections.abc import Callable, Mapping
from typing import Any, Final, Literal

from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_reserve, quota_failure, usage_settings

type _UnavailableInfo = Literal["usageLimitExceeded", "rateLimitExceeded", "serverOverloaded"]
ENGINE_UNAVAILABLE_ERROR_INFO: Final[frozenset[_UnavailableInfo]] = frozenset(
    {"usageLimitExceeded", "rateLimitExceeded", "serverOverloaded"}
)


# 401（authentication_error）と403（permission_error）は、認証情報の不備と権限の不足という別々の原因を持つが、いずれも
# 同じ候補での再試行では解消せず、別候補なら結果が変わり得る点で前2者と一致するため同じ集合の要素とする。
# 500（api_error）はサービス内部の失敗であり、候補の変更で解決するとは限らないため含めない。
# pyfltr: allow-comment(判断の理由)
type _UnavailableStatus = Literal[401, 403, 429, 529]
ENGINE_UNAVAILABLE_API_ERROR_STATUS: Final[frozenset[_UnavailableStatus]] = frozenset({401, 403, 429, 529})


# Codex CLI 0.159.1の`codex app-server generate-json-schema`が出力する`CodexErrorInfo`の列挙にはモデルの不受理を表す値
# がなく、接続先がモデルIDを拒否した失敗は`codexErrorInfo: other`で届く。
# その`message`はJSON文字列で、`error`オブジェクトが`type`・`code`・`param`を持ち、`param`が拒否した引数を示す（
# 2026-09-30、`param: "model"`の`invalid_parameter_value`）。 pyfltr: allow-comment(外部制約)
ENGINE_MODEL_REJECTED_REASON: Final = "modelRejected"


def failure_error(session: SessionState) -> Mapping[str, Any] | None:
    if session.status != "failed" or not isinstance(session.error, dict):
        return None
    return session.error


def error_info_reason(error: Mapping[str, Any]) -> _UnavailableInfo | None:
    error_info = error.get("codexErrorInfo")
    return error_info if isinstance(error_info, str) and error_info in ENGINE_UNAVAILABLE_ERROR_INFO else None


def waits_for_usage_limit(error: Mapping[str, Any]) -> bool:
    return isinstance(error.get("usageLimit"), dict) and error.get("configuredModelChanged") is not True


def usage_limit_reason(session: SessionState) -> str:
    if session.engine == "codex":
        return "usageLimitExceeded"
    limit_type = session.usage_limit.limit_type if session.usage_limit is not None else None
    return f"429:{limit_type or 'rate_limit'}"


def unavailable_api_status(error: Mapping[str, Any]) -> _UnavailableStatus | None:
    status = error.get("apiErrorStatus")
    return status if status in ENGINE_UNAVAILABLE_API_ERROR_STATUS else None


def rejected_parameter(error: Mapping[str, Any]) -> str | None:
    message = error.get("message")
    if not isinstance(message, str):
        return None
    try:
        payload = json.loads(message)
    except ValueError:
        return None
    body = payload.get("error") if isinstance(payload, dict) else None
    param = body.get("param") if isinstance(body, dict) else None
    return param if isinstance(param, str) else None


def model_rejection(error: Mapping[str, Any]) -> Literal["modelRejected"] | None:
    if error.get("apiErrorStatus") not in (None, 400, 404) or waits_for_usage_limit(error):
        return None
    if rejected_parameter(error) == "model":
        return ENGINE_MODEL_REJECTED_REASON
    for field in ("message", "stderr"):
        message = str(error.get(field) or "")
        if re.search(
            r"\b(?:model_not_found|(?:unknown|invalid|unsupported) model(?: ID)?(?:\s*:|$)|"
            r"models?[/ :]+[\w.\[\]-]+ (?:is )?(?:not found|not supported|does not exist)|"
            r"not_found_error.{0,80}model:\s*[\w-]+)",
            message,
            re.I | re.ASCII,
        ):
            return ENGINE_MODEL_REJECTED_REASON
    return None


def is_unstarted_connection_failure(
    *, engine: str, status: str, error: object, turn_seq: int, model_output_observed: bool
) -> bool:
    if engine != "claude" or status != "failed" or not isinstance(error, Mapping):
        return False
    if turn_seq > 1 or model_output_observed:
        return False
    if unavailable_api_status(error) is not None or model_rejection(error) is not None:
        return False
    details = error.get(quota_failure.CONNECTION_DETAILS_KEY)
    return isinstance(details, Mapping) and bool(details)


def unavailable_reason(
    session: SessionState,
    *,
    api_status_reason: Callable[[Any], str] = str,
    other_reason: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> str | None:
    error = failure_error(session)
    if error is None:
        return None
    reason = error_info_reason(error)
    if session.engine == "codex" and reason == "usageLimitExceeded":
        if error.get("configuredModelChanged") is True:
            return reason
        window = error.get("usageLimit")
        limit_type = window.get("type") if isinstance(window, dict) else None
        return None if should_wait("codex", limit_type if isinstance(limit_type, str) else None) else reason
    if reason is not None:
        return reason
    if waits_for_usage_limit(error):
        return None
    status = unavailable_api_status(error)
    if status is not None:
        return api_status_reason(status)
    return other_reason(error) if other_reason is not None else None


def usage_limit_resets_at(window: Mapping[str, Any]) -> datetime.datetime | None:
    raw = window.get("resetsAt")
    if not isinstance(raw, str):
        return None
    with contextlib.suppress(ValueError):
        resets_at = datetime.datetime.fromisoformat(raw)
        return resets_at if resets_at.tzinfo is not None else None
    return None


def limit_retained_until(session: SessionState, now: datetime.datetime) -> datetime.datetime | None:
    error = failure_error(session)
    if session.engine == "agy" and error is not None and isinstance(window := error.get("usageLimit"), dict):
        resets_at = usage_limit_resets_at(window)
        return resets_at if resets_at is not None and resets_at > now else None
    if session.engine != "codex" or error is None or error_info_reason(error) != "usageLimitExceeded":
        return None
    window = error.get("usageLimit")
    raw = window.get("resetsAt") if isinstance(window, dict) else None
    if isinstance(raw, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            resets_at = usage_settings.deadline(raw)
            if resets_at > now.timestamp():
                return datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    observed = codex_reserve.limit_reached_reset(now=now.timestamp())
    return None if observed is None else datetime.datetime.fromtimestamp(observed, datetime.UTC)

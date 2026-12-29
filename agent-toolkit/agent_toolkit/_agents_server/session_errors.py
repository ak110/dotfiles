from __future__ import annotations

import contextlib
import logging
import typing

from agent_toolkit._common.next_action import ActionableError

KILL_NOT_DELIVERED_NEXT_ACTION = (
    "`atk agents wait`で状態を確認し、ターンが続いていて中断が必要なら`atk agents kill`を再発行する。"
    "再発行も配送を確定できなければ同じ前提で繰り返さず、`atk agents show`で所有サーバーと活動を確かめる。"
    "`last_action`がコマンドの実行のまま続く間と`api_error`が続く間は待機し、"
    "どちらも無く活動が止まっている時だけ停滞として巻き取る"
)


class OpeningTimeout(ActionableError):
    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        super().__init__(
            f"依頼は保存済みですが、期限内に起動の結果を確認できませんでした: {agent_id}",
            next_action=f"同じ依頼を再発行せず、`atk agents show {agent_id}`で状態を確かめる",
        )


class ProcessIdentityMismatch(PermissionError):
    pass


class SessionInitializationTimeoutError(RuntimeError):
    uncreated: bool = False


class OrganizationSettingsUnavailable(ActionableError, SessionInitializationTimeoutError):
    pass


def organization_settings_unavailable(error: BaseException, connection: str) -> OrganizationSettingsUnavailable | None:
    if "still loading your organization's settings" not in str(error).replace("’", "'"):
        return None
    return OrganizationSettingsUnavailable(
        f"Claude Codeが組織の設定を読み込めず、起動できなかった（接続={connection}）。"
        f"残高・利用枠・認証ではなく、回線の問題とみられる: {error}",
        next_action="`api.anthropic.com`への回線を確かめる。"
        "回復したら、動いていた担当には`atk agents send-message`で続きを頼み、起動に失敗した担当は同じ工程で起動し直す",
    )


class DelegateBackendError(RuntimeError):
    pass


class ActionableRuntimeError(ActionableError, RuntimeError):
    pass


class CandidatesQuotaExhausted(ActionableRuntimeError):
    pass


CALLER_EXCLUDED_REASON = "呼出元が`excluded_engines`で外した"
START_FAILURE_KEY = "start_failure"
START_FAILURE_KINDS = ("no_candidates", "quota_exhausted", "unavailable")


START_NOT_CREATED_KEY = "start_not_created"
FULL_STAGE = "full"
_CONNECTION_KEY = "connection_kind"
START_NOT_CREATED_EXCEPTION_KEY = "start_not_created_exception"
START_NOT_CREATED_NEXT_ACTION_KEY = "start_not_created_next_action"


def mark_connection(error: BaseException, kind: str) -> None:
    setattr(error, _CONNECTION_KEY, kind)


def failed_connection(error: BaseException) -> str | None:
    """残高不足での切り替えで、起動の前に調べた接続とは変わることがある。 pyfltr: allow-comment(判断の理由)"""
    return getattr(error, _CONNECTION_KEY, None)


def mark_start_not_created(error: BaseException, stage: str) -> None:
    setattr(error, START_NOT_CREATED_KEY, stage)


@contextlib.contextmanager
def confirm_before_creation(stage: str) -> typing.Generator[None]:
    try:
        yield
    except Exception as error:
        mark_start_not_created(error, stage)
        raise


def refused_full(structured: typing.Mapping[str, object] | None) -> bool:
    return structured is not None and structured.get(START_NOT_CREATED_KEY) == FULL_STAGE


def start_not_created_evidence(error: BaseException | None) -> tuple[str, str] | None:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        value = getattr(error, START_NOT_CREATED_KEY, None)
        if isinstance(value, str) and value:
            return value, type(error).__name__
        error = error.__cause__
    return None


def stated_next_action(error: BaseException | None) -> str | None:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ActionableError):
            return error.next_action
        error = error.__cause__
    return None


def attach_start_failure(
    error: BaseException, kind: str, excluded: typing.Sequence[typing.Mapping[str, object]]
) -> BaseException:
    if kind not in START_FAILURE_KINDS:
        raise ValueError(kind)
    setattr(error, START_FAILURE_KEY, {"kind": kind, "excluded": excluded})
    if kind == "no_candidates":
        mark_start_not_created(error, "candidate_resolution")
    return error


def start_failure(error: BaseException | None) -> dict[str, typing.Any] | None:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        value = getattr(error, START_FAILURE_KEY, None)
        if isinstance(value, dict):
            return value
        error = error.__cause__
    return None


class StartInputError(ActionableError):
    def __init__(
        self,
        reason: str,
        *,
        next_action: str,
        kind: typing.Literal["missing_required", "type_mismatch", "other"] = "other",
    ) -> None:
        super().__init__(reason, next_action=next_action)
        self.kind = kind


class ActionableTimeoutError(ActionableError, TimeoutError):
    pass


class SessionOwnerGoneError(RuntimeError):
    pass


_LOG = logging.getLogger("agent-toolkit.agents-server.state")

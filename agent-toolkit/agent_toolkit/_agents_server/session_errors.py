from __future__ import annotations

import contextlib
import logging
import typing

from agent_toolkit._common.next_action import ActionableError

KILL_NOT_DELIVERED_NEXT_ACTION = (
    "`atk agents wait`で状態を確認し、turnが続いていて中断が必要なら`kill`を再発行する。"
    "再発行も配送を確定できなければ同じ前提で繰り返さず、`show`で所有サーバーと活動を確かめる。"
    "`last_action`がコマンドの実行のまま続く間と`api_error`が続く間は待機し、"
    "どちらも無く活動が止まっている時だけ停滞として巻き取る"
)


class ProcessIdentityMismatch(PermissionError):
    pass


class SessionInitializationTimeoutError(RuntimeError):
    uncreated: bool = False


class OrganizationSettingsUnavailable(ActionableError, SessionInitializationTimeoutError):
    """Claude Codeが組織の設定を読み込めず、依頼を受け取る前に終わった。起動し直せば続けられる。  pyfltr: allow-comment"""


def organization_settings_unavailable(error: BaseException, connection: str) -> OrganizationSettingsUnavailable | None:
    """SDKの起動の失敗が、認証や残高ではなく組織の設定の読み込みによるものなら、その失敗を返す。  pyfltr: allow-comment"""
    if "still loading your organization's settings" not in str(error).replace("’", "'"):
        return None
    return OrganizationSettingsUnavailable(
        f"Claude Codeが組織の設定を読み込めず、起動できなかった（接続={connection}）。"
        f"残高・利用枠・認証ではなく、回線の問題とみられる: {error}",
        next_action="`api.anthropic.com`への回線を確かめる。"
        "回復したら、動いていた担当には`atk agents send-message`で続きを頼み、起動に失敗した担当は同じ工程で起動し直す",
    )


class DelegateBackendError(RuntimeError):
    """委譲先CLIの起動、または委譲先CLIとの通信の形式が想定と異なることを示す。

    MCPのツール処理の共通層は本例外を受け取ると、CLIの導入と認証の確認と別engineでの再起動を次の操作として返す。
    """


class ActionableRuntimeError(ActionableError, RuntimeError):
    pass


class CandidatesQuotaExhausted(ActionableRuntimeError):
    """すべての起動候補が利用枠（利用上限、取り置き、週次枠の保護）で外れ、`start`が起動できなかった。  pyfltr: allow-comment"""


CALLER_EXCLUDED_REASON = "呼出元が`excluded_engines`で外した"
"""`start`の`excluded_engines`で外した候補の除外理由。  pyfltr: allow-comment

利用枠の理由と同じく、他の候補の不成立が全て利用枠によるかの判定（`CandidatesQuotaExhausted`）からは除く。
"""
START_FAILURE_KEY = "start_failure"
"""起動候補が残らず`start`が起動できなかった時、誤り応答の構造化欄と`start_status`の記録に載せる鍵。  pyfltr: allow-comment

値は`{"kind": <START_FAILURE_KINDS>, "excluded": [{"engine", "model", "effort", "reason"}]}`で、
呼出元（process-loopのスーパーバイザー）が応答本文を読まずに、利用枠による不成立と他の不成立を区別するために使う。
"""
START_FAILURE_KINDS = ("no_candidates", "quota_exhausted", "unavailable")
"""`no_candidates`は候補の解決で候補が残らない、`quota_exhausted`は試した候補が全て利用枠で外れた、
`unavailable`は他の理由を含む不成立。  pyfltr: allow-comment
"""


START_NOT_CREATED_KEY = "start_not_created"
FULL_STAGE = "full"
"""満員か負荷で断った時の、作成前の段階の名前。頼み直せば始められる。  pyfltr: allow-comment"""
START_NOT_CREATED_EXCEPTION_KEY = "start_not_created_exception"
START_NOT_CREATED_NEXT_ACTION_KEY = "start_not_created_next_action"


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
    """ツールの誤り応答の構造化欄が、満員か負荷で断られた起動を示すか。  pyfltr: allow-comment"""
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
    """例外とその原因の連鎖から、起動の不成立の構造を探す。  pyfltr: allow-comment"""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        value = getattr(error, START_FAILURE_KEY, None)
        if isinstance(value, dict):
            return value
        error = error.__cause__
    return None


class LaunchInputError(ActionableError):
    pass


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

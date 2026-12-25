"""MCPのエラー応答は多くのクライアントが本文だけをモデルへ渡すため、構造化した欄でなく`次の操作: `と同じ形の行で載せる。
pyfltr: allow-comment(判断の理由)
"""

import re
from collections.abc import Awaitable

from agent_toolkit._common.next_action import ActionableError

PREFIX = "配送区分: "
RESENDABLE = "resendable"
REJECTED = "rejected"
UNDETERMINED = "undetermined"
UNCONFIRMED_REPLY_NEXT_ACTION = (
    "同じIDでも別IDでも送り直さない。"
    "`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」に従い、受信側の記録から当該指示の受理の根拠を照合する。"
    "根拠が不足する間は保留し、`atk agents wait`で正式な終了または失敗を受けたら再確認する。"
    "`atk agents show`で担当の状態を確かめ、書き込みの解放と受理の根拠を照合して後任の要否を判断する。"
    "停止後に本文が見つからないだけでは未配送としない"
)
VALUES = frozenset({RESENDABLE, REJECTED, UNDETERMINED})
_ATTRIBUTE = "delivery_class"


def wake_attempt(delivery_id: str) -> str | None:
    match = re.fullmatch(r".+-wake-[0-9]+-([a-f0-9]{32})", delivery_id)
    return match[1] if match else None


def mark[E: BaseException](error: E, value: str) -> E:
    if value not in VALUES:
        raise ValueError(f"unknown delivery class: {value}")
    setattr(error, _ATTRIBUTE, value)
    return error


def classify(error: BaseException) -> str:
    value = getattr(error, _ATTRIBUTE, None)
    return value if value in VALUES else UNDETERMINED


def annotate(error: ActionableError) -> ActionableError:
    if parse(error.reason) is None:
        error.reason = f"{error.reason}\n{PREFIX}{classify(error)}"
        error.args = (error.reason, *error.args[1:])
    return error


async def classified[T](call: Awaitable[T]) -> T:
    try:
        return await call
    except ActionableError as error:
        annotate(error)
        raise
    except Exception as error:
        classification = classify(error)
        raise annotate(
            mark(
                ActionableError(
                    str(error) or type(error).__name__,
                    next_action=(
                        "本文は未配送。拒否の理由が示す条件を解消してから、同じ内容で`atk agents send-message`を再実行する"
                        if classification == RESENDABLE
                        else "同じ本文をすぐに再送せず、`atk agents show`で対象の状態を、"
                        "必要に応じて`atk agents wait`で結果を確認する。"
                        "未配送と確かめられた場合だけ`atk agents send-message`を再送する"
                    ),
                ),
                classification,
            )
        ) from error


def parse(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith(PREFIX) and (value := line.removeprefix(PREFIX).strip()) in VALUES:
            return value
    return None

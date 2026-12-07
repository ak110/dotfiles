"""`send_message`の拒否が配送についてどこまで確定したかを、拒否文の固定接頭辞の行で示す。

MCPのエラー応答は多くのクライアントが本文だけをモデルへ渡すため、構造化した欄でなく`次の操作: `と同じ形の行で載せる。
CLIの`atk agents send-message`も同じ本文を出す。拒否を作る箇所が`mark`で区分を付け、付かない例外は`UNDETERMINED`とする。
pyfltr: allow-comment
"""

from agent_toolkit._common.next_action import ActionableError

PREFIX = "配送区分: "
RESENDABLE = "resendable"
"""未配送。待つか条件が整えば同じ内容を送り直せる。  pyfltr: allow-comment"""
REJECTED = "rejected"
"""この会話へは同じ内容では送れない（再開不能か入力の不備）。  pyfltr: allow-comment"""
UNDETERMINED = "undetermined"
"""配送されたか不明。確かめてから判断する。  pyfltr: allow-comment"""
VALUES = frozenset({RESENDABLE, REJECTED, UNDETERMINED})
_ATTRIBUTE = "delivery_class"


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


def parse(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith(PREFIX) and (value := line.removeprefix(PREFIX).strip()) in VALUES:
            return value
    return None

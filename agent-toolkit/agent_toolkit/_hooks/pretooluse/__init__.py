"""PreToolUse統合フックの責務別実装。"""


def main(payload_text: str) -> int:
    # pyfltr: allow-comment サブモジュールの読み込みがdispatchまで巻き込む循環importにならないよう、関数内で読み込む。
    from agent_toolkit._hooks.pretooluse import dispatch  # noqa: PLC0415

    return dispatch.main(payload_text)


__all__ = ["main"]

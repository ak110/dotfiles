"""PreToolUse統合フックの責務別実装。"""


def main(payload_text: str) -> int:  # pylint: disable=import-outside-toplevel
    # pyfltr: allow-comment サブモジュールの読み込みがdispatchまで巻き込む循環importにならないよう、関数内で読み込む。
    from agent_toolkit._hooks import notice_render, termination_evidence  # noqa: PLC0415
    from agent_toolkit._hooks.notice import formatter  # noqa: PLC0415
    from agent_toolkit._hooks.pretooluse import dispatch  # noqa: PLC0415

    notices: tuple[str, ...] = ()
    try:
        termination_evidence.observe_tool(payload_text, after=False)
    except (OSError, ValueError, TypeError, KeyError) as error:
        notices = (
            formatter("pretooluse")(
                notice_render.tool_start_record_failed(error=str(error)),
                tag="warn",
                removable_cause=False,
            ),
        )
    return dispatch.main(payload_text, initial_notices=notices)


__all__ = ["main"]

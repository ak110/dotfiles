"""PreToolUse統合フックの責務別実装。"""

from agent_toolkit._hooks import termination_evidence
lazy from agent_toolkit._hooks.notice import formatter
lazy from agent_toolkit._hooks.notice_render import tool_start_record_failed
lazy from agent_toolkit._hooks.pretooluse import dispatch as _dispatch


def main(payload_text: str) -> int:
    notices: tuple[str, ...] = ()
    try:
        termination_evidence.observe_tool(payload_text, after=False)
    except (OSError, ValueError, TypeError, KeyError) as error:
        notices = (
            formatter("pretooluse")(
                tool_start_record_failed(error=str(error)),
                tag="warn",
                removable_cause=False,
            ),
        )
    return _dispatch.main(payload_text, initial_notices=notices)


__all__ = ["main"]

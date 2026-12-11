"""Codexが出力を省略したときの包絡の識別と、省略を回収させる通知。"""

from __future__ import annotations

import re

lazy from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._hooks.notice_render import truncated_output

_ENVELOPE = re.compile(r"Warning: truncated output \(original token count: (\d+)\)")


def truncation_notice(response: object) -> NoticeText | None:
    if not isinstance(response, str) or (match := _ENVELOPE.match(response)) is None:
        return None
    return truncated_output(tokens=match[1])

from __future__ import annotations

import re

ID_PREFIX = "a2-"
_SESSION_ID_PATTERN = re.compile(r"^[0-9A-Za-z_-]+$")


def valid_session_id(session_id: str) -> bool:
    return bool(session_id and _SESSION_ID_PATTERN.fullmatch(session_id))


def is_agent_id(value: object) -> bool:
    return isinstance(value, str) and value.startswith(ID_PREFIX)


def submitted_agent_id(request_id: str) -> str:
    return f"{ID_PREFIX}{request_id}"

from __future__ import annotations

from collections.abc import Mapping

from agent_toolkit._atk.wi import headings

PRIORITY_KEY = "priority"
OPERATION_KEY = "priority_operation"
URGENT = "urgent"
REASON_HEADING = "優先の根拠"
LEGACY_REASON_KEYS = ("priority_impact", "priority_evidence", "priority_release")


def priority_of(metadata: Mapping[str, object]) -> str:
    return URGENT if metadata.get(PRIORITY_KEY) == URGENT else "normal"


def reason_of(metadata: Mapping[str, object], body: str) -> str | None:
    if priority_of(metadata) != URGENT:
        return None
    lines = headings.last_h2_section_lines(body, REASON_HEADING)
    if lines is not None:
        return "\n".join(lines).strip() or None
    legacy = [metadata.get(key) for key in LEGACY_REASON_KEYS]
    if all(isinstance(value, str) and value.strip() for value in legacy):
        return "\n".join(str(value).strip() for value in legacy)
    return None

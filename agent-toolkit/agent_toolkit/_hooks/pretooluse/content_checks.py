from __future__ import annotations

import pathlib
import re

lazy from agent_toolkit._hooks import notice_render
lazy from agent_toolkit._hooks import (
    tool_input as _hook_tool_input,
)
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice_render import trailing_tool_boundary
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice

_REPLACEMENT_CHAR = "\ufffd"


def _materialize_cached(
    operation: _hook_tool_input.EditOperation,
    index: int,
    images: dict[int, _hook_tool_input.MaterializedEdit | None],
) -> _hook_tool_input.MaterializedEdit | None:
    if index not in images:
        images[index] = _hook_tool_input.materialize(operation)
    return images[index]


_TRAILING_TOOL_BOUNDARY_RE = re.compile(r"</content>\s*</invoke>\s*\Z")


def _collect_edit_operation_warnings(
    tool_name: str,
    operation: _hook_tool_input.EditOperation,
    index: int,
    images: dict[int, _hook_tool_input.MaterializedEdit | None],
) -> list[str]:
    fields = [(fragment.label, fragment.after) for fragment in operation.fragments]
    display_path = operation.display_path
    boundary_warning = None
    if pathlib.PurePath(operation.path).suffix.lower() == ".py":
        image = _materialize_cached(operation, index, images)
        if image is not None and _TRAILING_TOOL_BOUNDARY_RE.search(image.after_image) is not None:
            boundary_warning = _llm_notice(
                trailing_tool_boundary(path=display_path),
                tag=_WARN_TAG,
            )
    content = operation.whole_after_text
    bom_warning = None
    if (
        tool_name == "Write"
        and display_path.lower().endswith((".ps1", ".ps1.tmpl"))
        and content is not None
        and not content.isascii()
        and not content.startswith("\ufeff")
    ):
        bom_warning = _llm_notice(notice_render.powershell_missing_bom(path=display_path), tag=_WARN_TAG)
    candidates = [
        _warn_mojibake(tool_name, fields, subject=display_path),
        bom_warning,
        boundary_warning,
    ]
    warnings = [warning for warning in candidates if warning is not None]
    return warnings


def _warn_mojibake(tool_name: str, fields: list[tuple[str, str]], *, subject: str = "") -> str | None:
    for field, value in fields:
        position = value.find(_REPLACEMENT_CHAR)
        if position == -1:
            continue
        return _llm_notice(
            notice_render.replacement_character(tool_name=tool_name, field=field, value=value, position=position),
            tag=_WARN_TAG,
            subject=subject,
        )
    return None

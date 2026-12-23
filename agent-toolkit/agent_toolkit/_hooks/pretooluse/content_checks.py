r"""PreToolUse統合フックのうち、編集内容とユーザー向け本文について警告するか判定する。"""

from __future__ import annotations

import pathlib
import re

lazy from agent_toolkit._hooks import notice_render
lazy from agent_toolkit._hooks import (
    tool_input as _hook_tool_input,
)
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice_render import powershell_line_endings, trailing_tool_boundary
lazy from agent_toolkit._hooks.pretooluse.notices import _llm_notice
lazy from agent_toolkit._plan.path_kinds import is_plan_adjunct_file, is_plan_main_file

# U+FFFD（REPLACEMENT CHARACTER）: UTF-8デコード失敗時の代替文字
_REPLACEMENT_CHAR = "\ufffd"


def _is_plan_file_or_adjunct(file_path: str) -> bool:
    return is_plan_main_file(file_path) or is_plan_adjunct_file(file_path)


def _materialize_cached(
    operation: _hook_tool_input.EditOperation,
    index: int,
    images: dict[int, _hook_tool_input.MaterializedEdit | None],
) -> _hook_tool_input.MaterializedEdit | None:
    if index not in images:
        images[index] = _hook_tool_input.materialize(operation)
    return images[index]


_TRAILING_TOOL_BOUNDARY_RE = re.compile(r"</content>\s*</invoke>\s*\Z")


def _is_trailing_tool_boundary_target(file_path: str) -> bool:
    suffix = pathlib.PurePath(file_path).suffix.lower()
    return suffix == ".py" or (suffix == ".md" and _is_plan_file_or_adjunct(file_path))


def _collect_edit_operation_warnings(
    tool_name: str,
    operation: _hook_tool_input.EditOperation,
    index: int,
    images: dict[int, _hook_tool_input.MaterializedEdit | None],
) -> list[str]:
    """1操作分の警告本文を順に集める。

    いずれも後続の編集で復元できる結果を対象とするため、
    `agent-basics:agent-hook-design/SKILL.md`「遮断と警告の選択」により警告で返す。
    """
    fields = [(fragment.label, fragment.after) for fragment in operation.fragments]
    display_path = operation.display_path
    boundary_warning = None
    if _is_trailing_tool_boundary_target(operation.path):
        image = _materialize_cached(operation, index, images)
        if image is not None and _TRAILING_TOOL_BOUNDARY_RE.search(image.after_image) is not None:
            boundary_warning = _llm_notice(
                trailing_tool_boundary(path=display_path),
                tag=_WARN_TAG,
                removable_cause=True,
            )
    candidates = [
        _warn_mojibake(tool_name, fields, subject=display_path),
        # PowerShellの改行要件はpatch断片のLF表現から判定できないため、Claudeの`Write`だけへ適用する。
        _check_ps1_eol(tool_name, fields, display_path) if tool_name == "Write" and _is_ps1(display_path) else None,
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
            removable_cause=True,
            subject=subject,
        )
    return None


def _is_ps1(file_path: str) -> bool:
    lowered = file_path.lower()
    return lowered.endswith(".ps1") or lowered.endswith(".ps1.tmpl")


def _check_ps1_eol(tool_name: str, fields: list[tuple[str, str]], file_path: str) -> str | None:
    """BOMなしのLF-only書き込みと改行規約の不一致を検出して警告本文を返す。

    書き込んだファイルは再作成で復元できるため、警告で返す。
    """
    for field, value in fields:
        if "\n" not in value:
            continue
        if "\r\n" in value:
            continue
        return _llm_notice(
            powershell_line_endings(tool_name=tool_name, field=field, path=file_path),
            tag=_WARN_TAG,
            removable_cause=True,
        )
    return None

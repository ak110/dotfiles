from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from agent_toolkit._common import message_format as _message_format

IMPROVEMENT_MARKER = "気付いた改善点:"
"""メインと委譲先が改善機会を報告する行の先頭。長い本文の短縮でも実際の行を保持する。"""

_RUNTIME_INSERTED_PREFIXES = (
    "You are Codex, an agent based on GPT-6.",
    "<system-reminder>",
    "[スーパーバイザーから ",
    "[監督から ",
    "[COMPACTION RECOVERY]",
    "This session is being continued",
    "<normative-context",
    *(f"<{element}" for element in _message_format.AUTO_ELEMENTS),
    "<task-notification>",
    "<command-name>",
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<bash-stdout>",
    "A session-scoped Stop hook is now active",
    "Goal check-in:",
    "Stop hook feedback:",
    "# AGENTS.md instructions",
    "<environment_context>",
    "Base directory for this skill:",
    "<multi_agent_mode>",
    "<multi_agent_role>",
    "You are `/root`, the primary agent in a team of agents collaborating to fulfill the user's goals.",
    "<skills_instructions>",
    "<permissions instructions>",
    "<recommended_plugins>",
    "<collaboration_mode>",
    "<plugins_instructions>",
    "<apps_instructions>",
    "<cross-session-message",
    "<model_switch>",
    "<turn_aborted>",
    "<codex_internal_context",
    "<hook_prompt",
    "<subagent_notification>",
    "Another Claude session sent a message:",
)
_SUBAGENT_HAND_BACK = re.compile(r'^\s*<agent-message from="[^"\r\n]+">\s*\[Subagent hand-back\]')


def is_subagent_hand_back(text: str) -> bool:
    return _SUBAGENT_HAND_BACK.match(text) is not None


def is_runtime_inserted_text(text: str) -> bool:
    stripped = text.lstrip()
    if stripped.startswith("<skill>") and "</skill>" in stripped:
        return True
    return stripped.startswith(_RUNTIME_INSERTED_PREFIXES) or is_subagent_hand_back(stripped)


def is_runtime_generated(entry: dict[str, Any]) -> bool:
    """Claude Codeが付けた挿入本文の構造標識を判定する。"""
    origin = entry.get("origin")
    return (
        entry.get("isMeta") is True
        or entry.get("turnCompanion") is True
        or isinstance(origin, dict)
        and origin.get("kind") == "plugin"
    )


# 委譲先は返却契約の行頭形式に加え、Markdownの箇条書きの項目記号を付けて報告することがある。
# 行頭0〜3スペースの後の`- `・`* `・`+ `・`1. `・`1) `を項目記号とし、4スペース以上とタブはコード例として除く。
_REPORT_LINE = re.compile(r"^ {0,3}(?:(?:[-*+]|\d+[.)])[ \t]+)?(.*?)\s*$")
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d+[.)])[ \t]")


def report_line(line: str) -> str | None:
    if line.startswith("\t") or line.lstrip().startswith(">"):
        return None
    if not _LIST_ITEM.match(line) and line.startswith("    "):
        return None
    matched = _REPORT_LINE.match(line)
    return matched[1] if matched else None


def improvement_line(line: str) -> str | None:
    body = report_line(line)
    return body if body is not None and body.startswith(IMPROVEMENT_MARKER) else None


def _unfenced_lines(text: str) -> list[str | None]:
    text = re.sub(rf"<({_message_format.AUTO_ELEMENT_NAME_PATTERN})(?:\s[^>]*)?>.*?</\1>", "", text, flags=re.DOTALL)
    found: list[str | None] = []
    fence: str | None = None
    for line in text.splitlines():
        marker = re.match(r"(`{3,}|~{3,})", line.lstrip())
        if marker:
            run = marker[1]
            if fence is None:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence):
                fence = None
            found.append(None)
        elif fence is None:
            found.append(line)
    return found


def report_lines(text: str) -> list[str]:
    return [body for line in _unfenced_lines(text) if line is not None and (body := report_line(line)) is not None]


def improvement_report_items(text: str) -> list[str]:
    found: list[str] = []
    in_list = False
    lines = _unfenced_lines(text)
    for i, line in enumerate(lines):
        if line is None:
            in_list = False
            continue
        body = report_line(line)
        in_list = in_list and bool(_LIST_ITEM.match(line))
        if body is None:
            continue
        if body in (IMPROVEMENT_MARKER, "改善案:") and i + 1 < len(lines) and _LIST_ITEM.match(lines[i + 1] or ""):
            in_list = True
        elif in_list or body.startswith(IMPROVEMENT_MARKER):
            found.append(body)
    return list(dict.fromkeys(found))


def reported_improvement_lines(text: str, *, deduplicate: bool = True) -> list[str]:
    found = [line for line in report_lines(text) if line.startswith(IMPROVEMENT_MARKER)]
    return list(dict.fromkeys(found)) if deduplicate else found


REFLECTION_CANDIDATE_MARKER = "振り返り候補:"


def reflection_candidate_lines(text: str) -> Iterator[tuple[int, str]]:
    text = re.sub(
        rf"<({_message_format.AUTO_ELEMENT_NAME_PATTERN})(?:\s[^>]*)?>.*?</\1>",
        lambda match: re.sub(r"[^\r\n]", "", match[0]),
        text,
        flags=re.DOTALL,
    )
    fence: str | None = None
    for index, line in enumerate(text.splitlines()):
        body = report_line(line)
        if fence is None:
            marker = re.match(r"(`{3,}|~{3,})", body or "")
            if marker:
                fence = marker[1]
            elif body is not None and body.startswith(REFLECTION_CANDIDATE_MARKER):
                yield index, body
        else:
            marker = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", line)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None

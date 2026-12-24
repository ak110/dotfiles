from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from agent_toolkit._common import message_format as _message_format
from agent_toolkit._common.requirement_units import without_fenced_blocks

IMPROVEMENT_MARKER = "気付いた改善点:"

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
    origin = entry.get("origin")
    return (
        entry.get("isMeta") is True
        or entry.get("turnCompanion") is True
        or isinstance(origin, dict)
        and origin.get("kind") == "plugin"
    )


_REPORT_LINE = re.compile(r"^ {0,3}(?:(?:[-*+]|\d+[.)])[ \t]+)?(.*?)\s*$")
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d+[.)])[ \t]")


def report_line(line: str) -> str | None:
    if line.startswith("\t") or line.lstrip().startswith(">"):
        return None
    if not _LIST_ITEM.match(line) and line.startswith("    "):
        return None
    matched = _REPORT_LINE.match(line)
    return matched[1] if matched else None


def _unfenced_lines(text: str) -> list[str | None]:
    text = re.sub(
        rf"<({_message_format.AUTO_ELEMENT_NAME_PATTERN})(?:\s[^>]*)?>.*?</\1>",
        lambda match: re.sub(r"[^\r\n]", "", match[0]),
        text,
        flags=re.DOTALL,
    )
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
        else:
            found.append(line if fence is None else None)
    return found


def report_lines(text: str) -> list[str]:
    return [body for line in _unfenced_lines(text) if line is not None and (body := report_line(line)) is not None]


_NO_IMPROVEMENT = re.compile(r"(?:特に)?(?:なし|無し|ありません)[。．.]?\s*(?:[（(].*[）)][。．.]?)?")


def has_content(text: str) -> bool:
    return bool(text.strip()) and _NO_IMPROVEMENT.fullmatch(text.strip()) is None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _following_items(lines: list[str | None], start: int) -> Iterator[tuple[int, int, str]]:
    marker = lines[start] or ""
    outer = _indent(marker) if _LIST_ITEM.match(marker) else -1
    base: int | None = None
    item: tuple[int, int, str] | None = None
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line is None:
            continue
        body = line.strip()
        if not body:
            if item and base is None:
                break
            continue
        indent = _indent(line)
        bullet = re.match(r"(?:[-*+]|\d+[.)])[ \t]+(.*)", body)
        if item and base is not None and indent >= base + 2:
            item = (item[0], index, f"{item[2]} {body}")
        elif bullet and indent > outer and (item is None or base is not None):
            if item:
                yield item
            base, item = indent, (index, index, bullet[1])
        elif base is None and indent > outer and not body.startswith((">", "#", IMPROVEMENT_MARKER)) and not bullet:
            item = (item[0], index, f"{item[2]} {body}") if item else (index, index, body)
        else:
            break
    if item:
        yield item


def improvement_entries(text: str) -> Iterator[tuple[int, int, str]]:
    lines = _unfenced_lines(text)
    after = -1
    for index, line in enumerate(lines):
        body = report_line(line) if line is not None and index > after else None
        if body is None or not body.startswith(IMPROVEMENT_MARKER):
            continue
        detail = body.removeprefix(IMPROVEMENT_MARKER).strip()
        entries = [(index, index, detail)] if detail else _following_items(lines, index)
        for first, last, found in entries:
            after = last
            content = found.removeprefix(IMPROVEMENT_MARKER).strip()
            if has_content(content):
                yield first, last, body if detail else f"{IMPROVEMENT_MARKER} {content}"


def reported_improvement_lines(text: str, *, deduplicate: bool = True) -> list[str]:
    found = [line for _, _, line in improvement_entries(text)]
    return list(dict.fromkeys(found)) if deduplicate else found


def notice_improvements(session: object, text: str) -> list[str]:
    prefix = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session}">'
    if not isinstance(session, str) or not session or not text.startswith('<atk-auto source="agents-notify" '):
        return reported_improvement_lines(text)
    body = without_fenced_blocks(text.splitlines())
    lines: list[str] = []
    depth = 0
    start = 0
    for index, line in enumerate(body):
        if line.startswith("<atk-auto ") and line.endswith(">") and line.count(">") == 1:
            if not depth:
                start = index
            depth += 1
        elif line == "</atk-auto>" and depth:
            depth -= 1
            if not depth and body[start] == prefix:
                lines.extend(reported_improvement_lines("\n".join(body[start + 1 : index])))
    return lines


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

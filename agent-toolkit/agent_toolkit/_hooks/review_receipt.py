from __future__ import annotations

import json
import pathlib

from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
from agent_toolkit._common.full_reads import full_reads, response_text, skill_entry
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.output_policy import REVIEW_RECEIPT_STATE, forget_guidance, remember_guidance
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._common.shell_segments import extract_execution_segments
from agent_toolkit._common.shell_tokens import is_agents_wait_command, is_atk_command
from agent_toolkit._hooks.agent_id import resolve_hook_agent_id
lazy from agent_toolkit._agents_server.result_projection import RESULT_GUIDANCE_NAMES, result_guidance_presented

_GUIDANCE = {
    "agent-basics:review-standards/SKILL.md": "SKILL.md",
    "agent-basics:reviewee-standards/references/reviewee.md": "reviewee.md",
}
_MCP_DELIVERY_TOOLS = frozenset(prefix + "send_message" for prefix in MCP_NAMESPACES)


def _review_document(path: pathlib.Path) -> bool:
    posix = path.as_posix()
    if posix.endswith("/skills/delegate/roles/reader-fit-review.parent.md"):
        return True
    entry = path if path.name == "SKILL.md" else path.parent.parent / "SKILL.md"
    if path.name == "SKILL.md":
        return skill_entry(entry) in {("agent-basics", "review-standards"), ("agent-basics", "reviewee-standards")}
    return posix.endswith("/references/reviewee.md") and skill_entry(entry) == ("agent-basics", "reviewee-standards")


def _wait_delivery(text: str) -> tuple[set[str], set[str]]:
    result: set[str] = set()
    presented: set[str] = set()
    in_body = False
    for line in split_lines(text):
        if line.startswith("本文開始:"):
            in_body = True
        elif line.startswith("本文終了:"):
            in_body = False
        elif not in_body and line.startswith("終了行:") and " status=completed " in line:
            fields, marker, value = line.partition(" read_requirements=")
            if marker:
                try:
                    names, _ = json.JSONDecoder().raw_decode(value)
                except json.JSONDecodeError:
                    continue
                if isinstance(names, list):
                    result.update(name for name in names if isinstance(name, str) and name in _GUIDANCE)
                    _, _, field = fields.partition(" next_action=")
                    try:
                        action = json.JSONDecoder().raw_decode(field)[0] if field.startswith('"') else field.split(" ", 1)[0]
                    except json.JSONDecodeError:
                        continue
                    presented.update(result_guidance_presented({"status": "completed", "next_action": action}))
        elif not in_body and line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            presented.update(result_guidance_presented(row))
    return result, presented


def _mcp_delivery(response: object) -> set[str]:
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            return set()
    if not isinstance(response, dict) or response.get("isError"):
        return set()
    result = response.get("structuredContent", response)
    previous = result.get("previous_result") if isinstance(result, dict) else None
    return result_guidance_presented(previous)


def is_mcp_delivery(tool_name: str) -> bool:
    return tool_name in _MCP_DELIVERY_TOOLS


def observe(payload: dict, session_id: str, tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    response = payload.get("tool_response")
    command = tool_input.get("command")
    required: set[str] = set()
    presented: set[str] = set()
    if isinstance(command, str) and any(
        item.resolved and is_agents_wait_command(item.tokens) for item in extract_execution_segments(command)
    ):
        required, presented = _wait_delivery(response_text(response))
    elif is_mcp_delivery(tool_name):
        presented = _mcp_delivery(response)
    read = {path.name: True for path in full_reads(tool_name, tool_input, response, cwd, _review_document)}
    if tool_name == "Skill" and tool_input.get("skill") in (
        "agent-basics:review-standards",
        "review-standards",
        "agent-basics:reviewee-standards",
        "reviewee-standards",
    ):
        read["SKILL.md"] = True
    if not required and not read and not presented:
        return []
    actor = resolve_hook_agent_id(payload)

    def remember(state: dict) -> dict:
        subjects = state.get(REVIEW_RECEIPT_STATE)
        subjects = dict(subjects) if isinstance(subjects, dict) else {}
        prior = subjects.get(actor, {})
        subjects[actor] = {
            **prior,
            "required": sorted(set(prior.get("required", [])) | required),
            "read": {**prior.get("read", {}), **read},
        }
        state = {**state, REVIEW_RECEIPT_STATE: subjects}
        return remember_guidance(state, actor, presented) if presented else state

    update_state(session_id, remember)
    return _missing(_receipt(payload, session_id)) if required else []


def _receipt(payload: dict, session_id: str) -> dict:
    subjects = read_state(session_id).get(REVIEW_RECEIPT_STATE)
    return subjects.get(resolve_hook_agent_id(payload), {}) if isinstance(subjects, dict) else {}


def _missing(prior: dict) -> list[str]:
    seen = prior.get("read", {})
    return [name for name in prior.get("required", []) if name in _GUIDANCE and seen.get(_GUIDANCE[name]) is not True]


def missing_before_response(payload: dict, session_id: str, tool_input: dict) -> list[str]:
    command = tool_input.get("command")
    if (
        not session_id
        or not isinstance(command, str)
        or not any(
            item.resolved and is_atk_command(item.tokens) and item.tokens[1:3] == ("review-table", "respond")
            for item in extract_execution_segments(command)
        )
    ):
        return []
    return _missing(_receipt(payload, session_id))


def forget_reads(session_id: str, actor: str, *, retain_requirements: bool) -> None:
    def forget(state: dict) -> dict | None:
        prior_state = state
        subjects = state.get(REVIEW_RECEIPT_STATE)
        if isinstance(subjects, dict) and actor in subjects:
            active = dict(subjects)
            prior = active.pop(actor)
            if retain_requirements:
                active[actor] = {**prior, "read": {}}
            state = {**state, REVIEW_RECEIPT_STATE: active}
        updated = forget_guidance(state, actor, set(RESULT_GUIDANCE_NAMES.values()))
        return updated if updated is not prior_state else None

    update_state(session_id, forget)

"""背景Bashの完了通知を、起動した呼び出しの結果として受け取る。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import re

lazy from agent_toolkit._common import session_state, transcript
lazy from agent_toolkit._hooks import transcript_scan as _transcript_scan
lazy from agent_toolkit._hooks.background_tasks_constants import _TASK_ID_RE, _TASK_NOTIFICATION_RE, _TOOL_USE_ID_RE

_PENDING_COMPLETION = "pending_bash_completion_prompt"
_STATUS_RE = re.compile(r"<status>(completed|failed)</status>")
_OUTPUT_RE = re.compile(r"<output-file>([^<]+)</output-file>")
_EXIT_RE = re.compile(r"<summary>[^\n]*?exit code ([0-9]+)\)?</summary>")


def _notification_task(prompt: object) -> str | None:
    if not isinstance(prompt, str) or _TASK_NOTIFICATION_RE.fullmatch(prompt.strip()) is None:
        return None
    ids = _TASK_ID_RE.findall(prompt)
    return ids[0] if len(ids) == 1 else None


def remember_bash_launch(session: str, task_id: str) -> None:
    def remember(state: dict) -> dict | None:
        pending = state.get(_PENDING_COMPLETION)
        if not isinstance(pending, dict):
            pending = {}
        if task_id in pending:
            return None
        return {**state, _PENDING_COMPLETION: {**pending, task_id: None}}

    session_state.update_state(session, remember)


def remember_completion_prompt(payload: dict, prompt: str) -> None:
    session, prompt_id = payload.get("session_id"), payload.get("prompt_id")
    if not isinstance(session, str) or not isinstance(prompt_id, str) or not prompt_id:
        return
    if (task_id := _notification_task(prompt)) is None:
        return

    def remember(state: dict) -> dict | None:
        pending = state.get(_PENDING_COMPLETION)
        if not isinstance(pending, dict) or task_id not in pending or pending[task_id] == prompt_id:
            return None
        return {**state, _PENDING_COMPLETION: {**pending, task_id: prompt_id}}

    session_state.update_state(session, remember)


def _delivered_completions(entries: list[dict], pending: dict[str, str]) -> dict[str, str]:
    delivered: dict[str, str] = {}
    prompt_id = ""
    for entry in entries:
        if not _transcript_scan.entry_in_scan_scope(entry, include_sidechain=False):
            continue
        if entry.get("type") == "user":
            if isinstance(current := entry.get("promptId"), str):
                prompt_id = current
            if "toolUseResult" in entry:
                continue
            origin, message = entry.get("origin"), entry.get("message")
            prompt = message.get("content") if isinstance(message, dict) else None
        elif entry.get("type") == "attachment":
            attachment = entry.get("attachment")
            if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
                continue
            origin, prompt = attachment.get("origin"), attachment.get("prompt")
        else:
            continue
        if (task_id := _notification_task(prompt)) is None or pending.get(task_id) != prompt_id:
            continue
        if isinstance(origin, dict) and origin.get("kind") == "task-notification" and isinstance(prompt, str):
            delivered[task_id] = prompt
    return delivered


def take_completed_bash_payloads(payload: dict) -> list[dict]:
    path, session = payload.get("transcript_path"), payload.get("session_id")
    if not isinstance(path, str) or not path or not isinstance(session, str):
        return []
    stored = session_state.read_state(session).get(_PENDING_COMPLETION)
    if not isinstance(stored, dict) or not stored:
        return []
    pending: dict[str, str] = {task_id: prompt_id for task_id, prompt_id in stored.items() if isinstance(prompt_id, str)}
    if not pending:
        return []
    entries = [entry for entry in transcript.read_transcript_entries(path) if entry.get("sessionId") == session]
    delivered = _delivered_completions(entries, pending)
    if not delivered:
        return []

    claimed: list[str] = []

    def take(state: dict) -> dict | None:
        current = state.get(_PENDING_COMPLETION)
        if not isinstance(current, dict):
            return None
        claimed.extend(task_id for task_id in delivered if pending[task_id] == current.get(task_id))
        if not claimed:
            return None
        if remaining := {task_id: prompt_id for task_id, prompt_id in current.items() if task_id not in claimed}:
            state[_PENDING_COMPLETION] = remaining
        else:
            state.pop(_PENDING_COMPLETION)
        return state

    if not session_state.update_state(session, take):
        return []
    results: list[dict] = []
    for task_id in claimed:
        if result := _completed_bash_payload({**payload, "prompt_id": pending[task_id]}, entries, delivered[task_id]):
            results.append(result)
    return results


def _completed_bash_payload(payload: dict, entries: list[dict], prompt: str) -> dict | None:
    notification = _TASK_NOTIFICATION_RE.fullmatch(prompt.strip())
    if notification is None:
        return None
    body = notification.group()
    task_ids = _TASK_ID_RE.findall(body)
    tool_ids = _TOOL_USE_ID_RE.findall(body)
    status = _STATUS_RE.findall(body)
    output = _OUTPUT_RE.findall(body)
    if len(task_ids) != 1 or len(tool_ids) > 1 or len(status) != 1 or len(output) != 1:
        return None
    if "<tool-use-id>" in body and not tool_ids:
        return None
    output_path = pathlib.Path(output[0])
    if not output_path.is_absolute():
        return None
    launch = _completed_launch(entries, task_ids[0], tool_ids[0] if tool_ids else None, output[0])
    if launch is None:
        return None
    tool_id, input_value, launch_cwd = launch
    try:
        if not output_path.is_file():
            return None
        stdout = output_path.read_text(encoding="utf-8", errors="replace")
    except OSError, ValueError:
        return None
    response: dict[str, str | int] = {"stdout": stdout}
    if exit_codes := _EXIT_RE.findall(body):
        response["exit_code"] = int(exit_codes[0])
    return {
        **payload,
        "hook_event_name": "PostToolUseFailure" if status[0] == "failed" else "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": tool_id,
        "tool_input": input_value,
        "tool_response": response,
        "cwd": launch_cwd,
    }


def _completed_launch(entries: list[dict], task_id: str, tool_id: str | None, output: str) -> tuple[str, dict, str] | None:
    matches: dict[str, str] = {}
    for entry in entries:
        response = entry.get("toolUseResult")
        message = entry.get("message")
        cwd = entry.get("cwd")
        if (
            entry.get("type") != "user"
            or not _transcript_scan.entry_in_scan_scope(entry, include_sidechain=False)
            or not isinstance(response, dict)
            or response.get("backgroundTaskId") != task_id
            or not isinstance(message, dict)
            or not isinstance(cwd, str)
        ):
            continue
        identifier = _transcript_scan.extract_tool_result_id(message)
        if identifier is None or (tool_id is not None and identifier != tool_id):
            continue
        for block in message["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("tool_use_id") != identifier:
                continue
            if any(
                f"Output is being written to: {output}." in text
                for text in _transcript_scan.tool_result_text_blocks(block.get("content"))
            ):
                matches[identifier] = cwd
    if len(matches) != 1:
        return None
    identifier, cwd = next(iter(matches.items()))
    for block in _transcript_scan.iter_assistant_blocks(entries):
        if block.get("type") == "tool_use" and block.get("name") == "Bash" and block.get("id") == identifier:
            value = block.get("input")
            if isinstance(value, dict) and isinstance(value.get("command"), str):
                return identifier, value, cwd
    return None

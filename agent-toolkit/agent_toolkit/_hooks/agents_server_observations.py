import hashlib
import json
import os

lazy from agent_toolkit._agents_server import shared_layout, shared_roots
lazy from agent_toolkit._common import agents_db
lazy from agent_toolkit._common.bash_invocations import bash_commands
lazy from agent_toolkit._common.file_lock import acquire_lock, release_lock
lazy from agent_toolkit._common.session_state import update_state
lazy from agent_toolkit._common.shell_tokens import is_agents_wait_command
lazy from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._hooks.notice_render import repeated_tool_outcome

REPEATED_OUTCOME_TOOL = "functions.exec"
_OPERATION_OBSERVATIONS = "recent_tool_operation_observations"
_OPERATION_WINDOW_SECONDS = 300


def _exec_envelope_outcome(response: object) -> str | None:
    if isinstance(response, dict):
        response = response.get("content")
    if isinstance(response, list) and len(response) >= 2:
        header, message = response[:2]
        if not all(isinstance(block, dict) and block.get("type") in {"input_text", "text"} for block in (header, message)):
            return None
        response = f"{header.get('text', '')}{message.get('text', '')}"
    if not isinstance(response, str):
        return None
    header, separator, output = response.partition("\nOutput:\n")
    lines = header.splitlines()
    if not separator or len(lines) != 2 or not lines[1].startswith("Wall time "):
        return None
    if lines[0] == "Script failed" and output.startswith("Script error:"):
        return "実行失敗"
    return "前進" if lines[0] == "Script completed" else None


def _operation_outcome(payload: dict) -> str | None:
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return "実行失敗"
    if payload.get("hook_event_name") != "PostToolUse":
        return None
    response = payload.get("tool_response")
    if (outcome := _exec_envelope_outcome(response)) is not None:
        return outcome
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except json.JSONDecodeError:
            return None
    if not isinstance(response, dict):
        return None
    structured = response.get("structuredContent")
    value = structured if isinstance(structured, dict) else response
    if any(part.get(key) is True for part in (response, value) for key in ("isError", "is_error", "timed_out")):
        return "実行失敗"
    exit_code = value.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return None
    return "前進" if exit_code == 0 else "実行失敗"


def operation_notice(payload: dict, *, now: float) -> NoticeText | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id or payload.get("tool_name") != REPEATED_OUTCOME_TOOL:
        return None
    if (outcome := _operation_outcome(payload)) is None:
        return None
    family = operation = REPEATED_OUTCOME_TOOL
    args = payload.get("tool_input")
    if isinstance(args, dict):
        target = tuple(args.get(key, "") for key in ("cwd", "input"))
        target = tuple(value[:1024] if isinstance(value, str) else "" for value in target)
    else:
        target = (args[:1024],) if isinstance(args, str) else ()
    signature = hashlib.sha256(json.dumps([operation, target]).encode()).hexdigest()
    notice = None

    def record(state: dict) -> dict | None:
        nonlocal notice
        observations = state.get(_OPERATION_OBSERVATIONS, {})
        previous = observations.get(family, {})
        elapsed = now - previous.get("at", -_OPERATION_WINDOW_SECONDS)
        if elapsed < 0:
            return None
        if elapsed >= _OPERATION_WINDOW_SECONDS:
            previous = {}
        last_progress = previous.get("progress")
        count = 0
        if outcome == "前進":
            if previous.get("status") == outcome and last_progress == operation:
                return None
            last_progress = operation
        else:
            same_status = previous.get("status") == outcome
            same_target = previous.get("signature") == signature
            count = min(previous.get("count", 0) + 1, 3) if same_status else 1
            if count == 2:
                notice = repeated_tool_outcome(
                    family=family,
                    operation=operation,
                    previous_operation=None if same_target else previous["operation"],
                    outcome=outcome,
                    last_progress=last_progress,
                )
        current = {
            "at": now,
            "operation": operation,
            "status": outcome,
            "signature": signature,
            "count": count,
            "progress": last_progress,
        }
        return {**state, _OPERATION_OBSERVATIONS: {**observations, family: current}}

    return notice if update_state(session_id, record) else None


def runs_agents_wait(command: object) -> bool:
    return isinstance(command, str) and any(map(is_agents_wait_command, bash_commands(command)))


def receivable_agents(conversation_id: str | None) -> dict[str, bool]:
    try:
        identity = shared_roots.resolve_wait_identity(os.environ, None)
    except ValueError:
        identity = None
    if identity is None:
        root, writer, recipient = None, None, conversation_id
    else:
        root, writer = identity.root_session_id, identity.file_name
        recipient = conversation_id or shared_roots.wait_recipient(os.environ, root)
    return agents_db.receivable(root, writer, recipient, parent=os.environ.get(agents_db.AGENT_ENV))


def pending_agents(conversation_id: str | None) -> list[str]:
    return sorted(agent_id for agent_id, waited in receivable_agents(conversation_id).items() if waited)


def waits_for_agents() -> bool:
    """`atk agents wait`は、受け取れる担当の全部を1つのロックの下で待つ。 pyfltr: allow-comment(外部制約)"""
    identity = shared_roots.resolve_wait_identity(os.environ, None)
    return identity is not None and identity.file_name in _held_wait_lock_owners(identity.root_session_id)


def _held_wait_lock_owners(root_session_id: str) -> list[str]:
    lock_directory = shared_layout.status_directory(root_session_id) / "wait-locks"
    try:
        lock_paths = sorted(lock_directory.glob("*.lock"))
    except OSError:
        return []
    owners: list[str] = []
    for lock_path in lock_paths:
        try:
            with lock_path.open("r+b") as lock_file:
                try:
                    acquire_lock(lock_file, blocking=False)
                except OSError:
                    owners.append(lock_path.name.removesuffix(".lock"))
                else:
                    release_lock(lock_file)
        except OSError:
            continue
    return owners

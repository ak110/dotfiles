from agent_toolkit._common import completion_exit, session_registry, uwi_watch
from agent_toolkit._hooks import delivered_repost_gate, work_contract
from agent_toolkit._hooks.background_tasks import pending_async_status
from agent_toolkit._hooks.background_tasks_notifications import queued_contents
from agent_toolkit._hooks.host import is_codex_payload
from agent_toolkit._hooks.transcript_scan import read_stop_entries


def has_running_delegations(session_id: str) -> bool:
    for child in sorted(work_contract.owned_delegations(session_id)):
        phase = session_registry.resolve(child).phase
        if phase in session_registry.ACTIVE_PHASES:
            return True
        if phase is session_registry.Phase.UNREADABLE:
            raise ValueError(f"委譲先{child}の登録を読めない")
    return False


def _undelivered_input(entries: list[dict]) -> bool:
    # REPLの記録（`<event kind="repl-eval" ...>`）は、配送済みでも待ち行列に残ることがあり、担当が扱う入力でもない。
    # pyfltr: allow-comment(外部制約)
    return any(not content.lstrip().startswith("<event ") for content in queued_contents(entries))


def waiting(payload: dict, session_id: str, state: dict) -> bool:
    source = payload.get("transcript_path")
    path = source if isinstance(source, str) else ""
    if delivered_repost_gate.awaits_answer(uwi_watch.awaiting(state)) or has_running_delegations(session_id):
        return True
    if is_codex_payload(payload):
        return False
    entries = read_stop_entries(path) if path else []
    if completion_exit.turn_reserves_compaction(entries) or _undelivered_input(entries):
        return True
    tasks = payload.get("background_tasks")
    return pending_async_status(path, session_id, background_tasks=tasks, session_state=state) != "complete"

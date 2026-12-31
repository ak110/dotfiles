from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple, cast

from agent_toolkit._agents_server import (
    context_usage,
    delegation_ownership,
    delivery_records,
    result_projection,
    session_listing,
    shared_layout,
    shared_roots,
    state,
)
from agent_toolkit._common import agents_db, delegated_session, session_registry
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server import result_contract, runner_client


class Viewer(NamedTuple):
    resolution: shared_roots.ConversationRootResolution | None
    logical_owner: str | None
    evaluation_subject: bool

    @property
    def root(self) -> str | None:
        return None if self.resolution is None else self.resolution.root_session_id


def viewer(environment: Mapping[str, str]) -> Viewer:
    resolution = shared_roots.resolve_conversation_root(environment)
    return Viewer(
        resolution,
        delegated_session.current_conversation_session_id(environment)
        or environment.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
        or (resolution.current_session_id if resolution is not None else None),
        delegated_session.is_evaluation_subject(environment),
    )


def groups(selected: Viewer, *, human: bool, include_terminated: bool) -> session_listing.Groups:
    found = session_listing.list_groups(
        human=human and not selected.evaluation_subject,
        root_session_id=selected.root,
        include_terminated=include_terminated,
        logical_owner=selected.logical_owner,
    )
    return session_listing.with_released(found) if include_terminated else found


def listing(found: session_listing.Groups, omitted: int = 0, *, compact: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {
        "sessions": [public_session(session, compact=compact) for _, sessions in found for session in sessions]
    }
    if omitted:
        result["ended_omitted"] = {"count": omitted, "next_action": session_listing.ENDED_OMITTED_NEXT_ACTION}
    return result


def details(selected: Viewer, session_id: str, *, delivery_id: str | None = None, human: bool = False) -> dict[str, Any]:
    if selected.evaluation_subject:
        visible = groups(selected, human=False, include_terminated=True)
        session = next((row for _, rows in visible for row in rows if row["session_id"] == session_id), None)
        transfer = None
    else:
        transfer = delegation_ownership.lookup(session_id) if selected.logical_owner is not None else None
        if transfer is not None and transfer.owner != selected.logical_owner:
            raise delegation_ownership.transferred_error(session_id, transfer.owner)
        session = session_listing.transferred_session(transfer) if transfer is not None else _select(session_id, selected.root)
    if session is None:
        raise ActionableError(
            Check.MISTAKE.explain(f"unknown session: {session_id}"),
            next_action=(
                "`atk agents list --include-terminated`で保持中のsession_idを確かめる。"
                "結果が必要なら`atk agents wait`を試し、無ければ検証済みの状態から新規に起動する"
            ),
        )
    public = public_session(session, detailed=True, human=human)
    if interrupted_turns := _registry_interrupted_turns(session_id):
        public["interrupted_turns"] = interrupted_turns
    if delivery_id and agents_db.is_agent_id(session_id):
        public["delivery"] = runner_client.delivery(session_id, delivery_id)
    elif delivery_id:
        root = (
            transfer.source_root
            if transfer is not None
            else (selected.root or shared_roots.find_root_session_id_for_session(session_id))
        )
        public["delivery"] = delivery_records.lookup(root, session_id, delivery_id)
    return public


def public_session(
    session: Mapping[str, Any], *, detailed: bool = False, human: bool = False, compact: bool = False
) -> dict[str, Any]:
    fields = (
        "session_id",
        "status",
        "label",
        "cwd",
        "engine",
        "result_available",
        "seconds_since_activity",
        "api_error",
        "quota_failure",
        "repeated_output",
        "released",
    )
    if not compact:
        fields += ("model", "effort", "connection", "last_action", "created_at", "started_at")
    if detailed:
        fields += ("model_type", "launch_kind", "prompt", "progress", "agent_message", "turn_start", "turn_id_known")
        fields += ("result_held",)
    result = {key: session[key] for key in fields if key in session}
    if session.get("repeated_output") == "repeating":
        result["display_status"] = "repeating"
    elif compact and session.get("status") == "running" and result_contract.wait_statement_target(session.get("last_action")):
        result["display_status"] = "waiting"
    elif idle := session_listing.idle_status(session):
        result["display_status"] = idle
    if detailed:
        preference = session.get("launch_preference")
        result["launch_preference"] = preference if isinstance(preference, dict) else {"reason": "unknown"}
    if human:
        # コンテキストの長さと使用率は、残量を気にして作業を縮めるのを防ぐため、エージェントへ返さない（20261106-132005-001.md）。 pyfltr: allow-comment(判断の理由)
        result.update(context_usage.fields(session.get("context_tokens"), session.get("context_window")))
    if detailed:
        result.update(state.fast_mode_fields(session.get("engine"), session.get("fast_mode")))
    if isinstance(result.get("api_error"), dict):
        result["api_error"] = {
            key: result["api_error"][key] for key in result_projection.API_ERROR_PUBLIC_KEYS if key in result["api_error"]
        }
    if (detailed or session.get("status") == "interrupted") and session.get("error"):
        result["error"] = result_projection.refresh_error_diagnostics(session["error"])
    if detailed:
        result.update((key, session[key]) for key in _OWNER_LOST_FIELDS if key in session)
    return result


_OWNER_LOST_FIELDS = ("ownership", "recorded_processes", "owner_root_session_id", "stranded_notice_count", "next_action")


def _registry_interrupted_turns(session_id: str) -> list[result_projection.InterruptedTurn]:
    if not shared_layout.valid_session_id(session_id):
        return []
    return result_projection.interrupted_turns_projection(session_registry.resolve(session_id).interrupted_turns)


def _select(session_id: str, root: str | None) -> session_listing.ListingRow | None:
    if agents_db.is_agent_id(session_id):
        if (row := agents_db.read(session_id)) is not None:
            session_listing.add_output_activity(row)
        return cast("session_listing.ListingRow | None", row)
    selected = (
        next((row for row in session_listing.load_sessions(root) if row["session_id"] == session_id), None)
        if root is not None
        else None
    )
    if selected is None:
        resolved = shared_roots.find_root_session_id_for_session(session_id)
        if resolved is not None and resolved != root:
            root = resolved
            selected = next((row for row in session_listing.load_sessions(root) if row["session_id"] == session_id), None)
    if selected is None and root is not None:
        selected = session_listing.retained_session(root, session_id)
    return selected if selected is not None else session_listing.registry_session(session_id, root)

from __future__ import annotations

import json
import logging
import os
import sqlite3

from agent_toolkit._common import delegated_session, session_layout
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks import host, message_format, notice
from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, resolve_hook_agent_id
lazy from agent_toolkit._agents_server import delegation_ownership, handoff_wait, notice_inbox, shared_roots
lazy from agent_toolkit._hooks.notice_render import upstream_notice_summary

_FIELD = "upstream_notice_delivery"
_LOG = logging.getLogger("agent-toolkit.hooks.upstream-notice")


def observe(payload: dict, session_id: str) -> str:
    if (
        resolve_hook_agent_id(payload) != MAIN_AGENT_ID
        or host.is_antigravity_payload(payload)
        or host.is_codex_payload(payload)
        and delegated_session.is_delegated(os.environ)
    ):
        return ""
    try:
        return _announce(payload, session_id)
    except OSError, ValueError, sqlite3.Error:
        _LOG.exception("上り通知の到着を確認できません。atk agents waitで受信箱を確認してください。")
        return ""


def _announce(payload: dict, session_id: str) -> str:
    env = dict(os.environ)
    if host.is_codex_payload(payload):
        env["CODEX_THREAD_ID"] = session_id
        env.pop("CLAUDE_CODE_SESSION_ID", None)
    else:
        env["CLAUDE_CODE_SESSION_ID"] = session_id
        env.pop("CODEX_THREAD_ID", None)
    identity = shared_roots.resolve_wait_identity(env, None)
    if identity is None:
        return ""
    root, writer = identity.root_session_id, identity.file_name
    transferred = delegation_ownership.children(session_id)
    pending = _inbox(root, writer, session_id)
    routes: dict[tuple[str, str], set[str]] = {}
    for item in transferred:
        source = item.source_root, item.source_writer
        if source != (root, writer):
            routes.setdefault(source, set()).add(item.session_id)
    for (old_root, old_writer), targets in routes.items():
        pending.update(_inbox(old_root, old_writer, session_id, only=targets))
    if transferred:
        for sender, stashed in handoff_wait.stashed_notice_names(transferred).items():
            previous_names, label = pending.get(sender, (set(), None))
            pending[sender] = previous_names | stashed, label
    if not pending:
        return ""
    waiting = handoff_wait.active_targets(root, writer, None)
    previous = read_state(session_id).get(_FIELD)
    known = notice.snapshot_names(previous.get("arrivals")) if isinstance(previous, dict) else set()
    new = []
    identified = set(known)
    for sender, (names, label) in sorted(pending.items()):
        if sender in waiting:
            continue
        fresh = names - known
        if not fresh:
            continue
        clean_label = "".join(char for char in label or "" if char.isprintable() and char not in "<>")[:80]
        source = f"{sender}（{clean_label}）" if clean_label else sender
        new.append(f"{source}から{len(fresh)}件")
        identified.update(fresh)
    if not new:
        return ""
    text = notice.informational(message_format.llm_notice(upstream_notice_summary(arrivals=new), "posttooluse"))
    still_pending = identified & {name for names, _label in pending.values() for name in names}
    notice.stage_delivery(text, session_id, _FIELD, "arrivals", json.dumps(sorted(still_pending)), replace=True)
    return text


def _inbox(root: str, writer: str, recipient: str, *, only: set[str] | None = None) -> dict[str, tuple[set[str], str | None]]:
    if not any(session_layout.notices_directory(root).glob("*.*.json")):
        return {}
    return notice_inbox.pending_names(root, writer, recipient, only=only)

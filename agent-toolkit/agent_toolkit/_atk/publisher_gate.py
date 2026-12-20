"""統合・リリース開始時に、呼び出し元と公開担当の稼働を照合する。  pyfltr: allow-comment"""

from __future__ import annotations

import os
from typing import Literal

from agent_toolkit._atk import config_repositories, config_settings, publisher
from agent_toolkit._atk.loop import place_status, state_file
from agent_toolkit._atk.wi import lease_owner
from agent_toolkit._common import session_launchers, session_registry, session_state
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.loop import runner
lazy from agent_toolkit._atk.wi import background_sync, sync

Caller = Literal["service", "standalone", "interactive"]
State = Literal["running", "stopped", "unknown"]


def publisher_state(owner: publisher.Publisher) -> State:
    if owner == publisher.here():
        return "running" if state_file.is_running(runner.root()) else "stopped"
    try:
        matches = {
            item.state
            for item in place_status.remote_states()
            if item.name == f"{owner.user}@{owner.host}" and item.system == owner.system
        }
    except OSError, ValueError:
        return "unknown"
    if matches == {place_status.STOPPED}:
        return "stopped"
    return "running" if place_status.RUNNING in matches else "unknown"


def _caller() -> Caller:
    """委譲先でも起動元と同じ区分を使う。  pyfltr: allow-comment"""
    state = state_file.read(runner.root()) or {}
    sessions = set(lease_owner.holder_sessions(os.environ))
    pending = list(sessions)
    while pending:
        session = pending.pop()
        if session in (state.get("supervisor_id"), state.get("orchestrator")):
            return "service"
        parent = session_launchers.read_launcher(session_registry.registry_directory() / f"{session}.json")
        if parent and parent not in sessions:
            sessions.add(parent)
            pending.append(parent)
    if any(session_state.read_state(name).get(session_state.PROCESS_WI_STATE_KEY) for name in sessions):
        return "standalone"
    return "interactive"


def _allowed(owner: publisher.Publisher | None, caller: Caller) -> bool:
    if owner is None:
        return True
    if caller == "service":
        return owner == publisher.here()
    if caller == "interactive" and owner == publisher.here():
        return True
    return publisher_state(owner) == "stopped"


def can_publish(repo: str) -> bool:
    """選定時の照会では担当を登録しない。  pyfltr: allow-comment"""
    return _allowed(publisher.get_publisher(repo), _caller())


def require_publisher(repo: str) -> None:
    """統合の直前に共有先の変更を読み直す。常駐だけが初回登録する。  pyfltr: allow-comment"""
    if not config_repositories.is_shared_id(repo):
        return
    caller = _caller()
    if caller == "service":
        owner = publisher.claim_publisher(repo)
    else:
        settings = config_settings.shared_storage_path()
        if settings is None:
            return
        notes = settings.parent
        with background_sync.exclusive(notes), sync.repo_lock(notes):
            sync.pull_remote(notes)
            owner = publisher.get_publisher(repo)
    if not _allowed(owner, caller):
        raise RuntimeError(
            Check.AUTHORITY.explain(
                f"公開担当は{owner}。統合せず、レビュー後にatk lane handoffで担当へ渡す。"
                f"ユーザーが指示した時だけ、移転先でatk config repos set {repo} --publisher here --user-instructionを使う"
            )
        )

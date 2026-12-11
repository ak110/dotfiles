"""終わった会話の領域を、日次の掃引が最終更新から1日で回収してよいかを判定する。

委譲先の`.owner-process`は担当より長く動く主体を記録する場合があるため、登録簿がある会話は登録簿の判定を優先する。
生存を確かめられた委譲元を持つ担当の領域と、処理中のAWIを着手した会話の領域は回収しない。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib
from collections.abc import Callable, Mapping

from agent_toolkit._atk.managed_temp import creation
from agent_toolkit._atk.managed_temp.ownership import marked_owner_alive
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY, WI_OWNER_KEY, WI_STATE_PROCESSING, WI_STATES
from agent_toolkit._common import private_notes, process_identity, registry_index, session_activity, session_registry, wi_layout

_FINISHED = frozenset({session_registry.Resolution.TERMINAL, session_registry.Resolution.RELEASED})

SessionAreas = Callable[[], dict[pathlib.Path, str]]


def registered_sessions() -> dict[pathlib.Path, str]:
    try:
        return {creation.session_temp_path(session_id): session_id for session_id in registry_index.entries()}
    except OSError, ValueError:
        return {}


def _root_process_alive(session_id: str | None) -> bool | None:
    identity = session_activity.recorded_root_process(session_id) if session_id else None
    if identity is None:
        return None
    try:
        return process_identity.ProcessIdentity.parse(identity.payload()).exists()
    except ValueError:
        return None


def session_finished(area: pathlib.Path, recorded: SessionAreas, registered: SessionAreas) -> tuple[bool, bool]:
    """会話の終了を確かめられたかと、その判定が登録簿によるかを返す。  pyfltr: allow-comment"""
    session_id = registered().get(area)
    if session_id is not None:
        state = session_registry.resolve(session_id).state
        if state in _FINISHED:
            return True, True
        if state is session_registry.Resolution.RUNNING:
            return False, True
    marked = marked_owner_alive(area)
    if marked is not None:
        return not marked, False
    return _root_process_alive(recorded().get(area)) is False, False


def _session_alive(session_id: str) -> bool:
    area = creation.find_session_temp(session_id)
    return (
        (area is not None and marked_owner_alive(area) is True)
        or session_registry.resolve(session_id).state is session_registry.Resolution.RUNNING
        or _root_process_alive(session_id) is True
    )


def _ancestor_alive(session_id: str, entries: Mapping[str, registry_index.Entry]) -> bool:
    seen = {session_id}
    entry = entries.get(session_id)
    parent = entry.launcher if entry is not None else None
    while parent is not None and parent not in seen:
        if _session_alive(parent):
            return True
        seen.add(parent)
        entry = entries.get(parent)
        parent = entry.launcher if entry is not None else None
    return False


def processing_sessions(notes: pathlib.Path) -> set[str]:
    """processingのWIの所有（`owner`と旧版の`lease`）が指す会話IDを返す。

    読めなければ`OSError`か`ValueError`を送出する。  pyfltr: allow-comment
    """
    try:
        notes.stat()
    except FileNotFoundError:
        return set()

    def fail(error: OSError) -> None:
        raise error

    sessions: set[str] = set()
    for path in wi_layout.iter_entry_paths(notes, legacy_states=WI_STATES, on_error=fail):
        text = path.read_text(encoding="utf-8")
        if WI_STATE_PROCESSING in text and (session := _lease_session(text)) is not None:
            sessions.add(session)
    return sessions


def _lease_session(text: str) -> str | None:
    """frontmatterの`state`と、所有（`owner`か旧版の`lease`）の`session`を行から読む。  pyfltr: allow-comment

    YAMLの解析器は`update-dotfiles`など掃引を呼ぶ起動部分の依存にないため、書き手（`atk wi start-processing`）の形だけを読む。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    top: dict[str, str] = {}
    lease: dict[str, str] = {}
    section = ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, _, value = line.strip().partition(":")
        value = value.strip().strip("'\"")
        if not line.startswith((" ", "\t")):
            section = key
            top[key] = value
        elif section in {WI_LEASE_KEY, WI_OWNER_KEY} and line.startswith(("  session:", "\tsession:")):
            lease[section] = value
    session = lease.get(WI_LEASE_KEY) or lease.get(WI_OWNER_KEY)
    return session if top.get("state") == WI_STATE_PROCESSING and session else None


def _leased_areas() -> set[pathlib.Path] | None:
    try:
        sessions = processing_sessions(private_notes.default_private_notes())
    except OSError, ValueError:
        return None
    return {creation.session_temp_path(session_id) for session_id in sessions} | {
        area for session_id in sessions if (area := creation.find_session_temp(session_id)) is not None
    }


class FinishedSessions:
    """判定の材料（登録簿と処理中のAWI）を最初に要るときに1回だけ読む。  pyfltr: allow-comment"""

    def __init__(self, recorded: SessionAreas) -> None:
        self._recorded = recorded
        self._loaded = False
        self._entries: dict[str, registry_index.Entry] = {}
        self._registered: dict[pathlib.Path, str] = {}
        self._leased: set[pathlib.Path] | None = None

    def registered(self) -> dict[pathlib.Path, str]:
        self._load()
        return self._registered

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            self._entries = registry_index.entries()
        except OSError, ValueError:
            # 委譲元を辿れないと、生存する会話が読む委譲先の領域を見分けられないため早期回収を止める。  # pyfltr: allow-comment
            return
        self._registered = {creation.session_temp_path(session_id): session_id for session_id in self._entries}
        self._leased = _leased_areas()

    def reclaimable(self, area: pathlib.Path) -> tuple[bool, bool]:
        """1日の期限を当ててよいかと、領域自身の`.owner-process`を保護から外すかを返す。  pyfltr: allow-comment"""
        self._load()
        if self._leased is None or area in self._leased:
            return False, False
        finished, by_registry = session_finished(area, self._recorded, self.registered)
        session_id = self._registered.get(area)
        if not finished or (session_id is not None and _ancestor_alive(session_id, self._entries)):
            return False, False
        return True, by_registry

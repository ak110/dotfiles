"""終わった会話と自動起動の一時領域を、最終更新からの経過時間に応じて回収してよいかを判定する。

手動起動の会話は最終更新から1日、自動起動の会話・作業契約・完了済み振り返り準備は1時間で回収する。
委譲先の`.owner-process`は担当より長く動く主体を記録する場合があるため、登録簿がある会話は登録簿の判定を優先する。
生存を確かめられた委譲元を持つ担当、処理中のAWIを着手した会話、待機中のオーケストレーター、未完了のrun-skillは回収しない。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Callable, Mapping

from agent_toolkit._atk.managed_temp import creation, paths
from agent_toolkit._atk.managed_temp.ownership import marked_owner_alive
from agent_toolkit._atk.wi.constants import WI_LEASE_KEY, WI_OWNER_KEY, WI_STATE_PROCESSING, WI_STATES
from agent_toolkit._common import (
    delegated_session,
    private_notes,
    process_identity,
    registry_index,
    session_activity,
    session_registry,
    session_review_storage,
    session_state,
    wi_layout,
)

_FINISHED = frozenset({session_registry.Resolution.TERMINAL, session_registry.Resolution.RELEASED})
_COMPLETED_BATCH_STATUSES = frozenset({"completed", "resolved"})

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


def _areas_for_sessions(sessions: set[str]) -> set[pathlib.Path]:
    return {creation.session_temp_path(session_id) for session_id in sessions} | {
        area for session_id in sessions if (area := creation.find_session_temp(session_id)) is not None
    }


def _leased_areas() -> set[pathlib.Path] | None:
    try:
        sessions = processing_sessions(private_notes.default_private_notes())
    except OSError, ValueError:
        return None
    return _areas_for_sessions(sessions)


def _extract_prompts(payload: Mapping[str, object]) -> list[str]:
    prompts: list[str] = []
    if isinstance(prompt := payload.get("prompt"), str) and prompt:
        prompts.append(prompt)
    for key in ("handoff_info", "resume_info", "codex_resume_info", "claude_resume_info", "agy_resume_info"):
        nested = payload.get(key)
        if isinstance(nested, Mapping) and isinstance(prompt := nested.get("prompt"), str) and prompt:
            prompts.append(prompt)
    return prompts


class FinishedSessions:
    """判定の材料（登録簿、処理中のAWI、自動再開対象の記録）を最初に要るときに1回だけ読む。  pyfltr: allow-comment"""

    def __init__(self, recorded: SessionAreas) -> None:
        self._recorded = recorded
        self._loaded = False
        self._registry_ok = False
        self._entries: dict[str, registry_index.Entry] = {}
        self._registered: dict[pathlib.Path, str] = {}
        self._leased: set[pathlib.Path] | None = None
        self._protected_ids: set[str] | None = None
        self._protected_areas: set[pathlib.Path] | None = None
        self._completed_run_skill_ids: set[str] = set()
        self._completed_run_skill_areas: set[pathlib.Path] = set()
        self._known_sessions: dict[pathlib.Path, str] = {}
        self._work_contracts_loaded = False
        self._active_contracts: set[pathlib.Path] | None = None
        self._review_batches_loaded = False
        self._reclaimable_batches: set[pathlib.Path] | None = None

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
        self._registry_ok = True
        self._registered = {creation.session_temp_path(session_id): session_id for session_id in self._entries}
        self._leased = _leased_areas()
        protected_ids, completed_run_skill = session_state.automated_session_records()
        self._protected_ids = protected_ids
        self._completed_run_skill_ids = completed_run_skill
        self._completed_run_skill_areas = _areas_for_sessions(completed_run_skill)
        self._known_sessions = {
            creation.session_temp_path(sid): sid for sid in (*session_state.listed_state_session_ids(), *completed_run_skill)
        }
        if protected_ids is not None:
            self._protected_areas = _areas_for_sessions(protected_ids)

    def _is_automated_session(self, area: pathlib.Path, session_id: str | None) -> bool:
        if (area / paths.AUTOMATED_SESSION_MARKER).is_file() or area in self._completed_run_skill_areas:
            return True
        if session_id is None:
            return False
        return (
            session_id in self._entries
            or session_id in self._completed_run_skill_ids
            or session_state.read_state(session_id).get(session_state.AUTOMATED_SESSION_KEY) is True
        )

    def reclaim_window(self, area: pathlib.Path) -> tuple[int | None, bool]:
        """早期回収に当てる秒数（手動1日・自動1時間、対象外はNone）と、登録簿判定かを返す。  pyfltr: allow-comment"""
        self._load()
        if (
            not self._registry_ok
            or self._leased is None
            or self._protected_ids is None
            or self._protected_areas is None
            or area in self._leased
            or area in self._protected_areas
        ):
            return None, False
        finished, by_registry = session_finished(area, self._recorded, self.registered)
        session_id = self._registered.get(area) or self._recorded().get(area) or self._known_sessions.get(area)
        if session_id is not None and session_id in self._protected_ids:
            return None, False
        if not finished or (
            session_id is not None and session_id in self._entries and _ancestor_alive(session_id, self._entries)
        ):
            return None, False
        if self._is_automated_session(area, session_id):
            return paths.AUTOMATED_SESSION_MAX_AGE_SECONDS, by_registry
        return paths.FINISHED_SESSION_MAX_AGE_SECONDS, by_registry

    def reclaimable(self, area: pathlib.Path) -> tuple[bool, bool]:
        """早期回収の期限を当ててよいかと、領域自身の`.owner-process`を保護から外すかを返す。  pyfltr: allow-comment"""
        window, by_registry = self.reclaim_window(area)
        return window is not None, by_registry

    def _active_work_contracts(self, temp_root: pathlib.Path) -> set[pathlib.Path] | None:
        if self._work_contracts_loaded:
            return self._active_contracts
        self._work_contracts_loaded = True
        self._load()
        if not self._registry_ok or self._leased is None or self._protected_ids is None or self._protected_areas is None:
            return None
        try:
            pending_ids = registry_index.pending_session_ids()
        except OSError, ValueError:
            return None
        registry_dir = session_registry.registry_directory()
        active: set[pathlib.Path] = set()
        for session_id in self._entries:
            session_area = creation.session_temp_path(session_id)
            in_use = (
                session_id in pending_ids
                or session_id in self._protected_ids
                or session_area in self._leased
                or session_area in self._protected_areas
                or session_registry.resolve(session_id).state not in _FINISHED
                or _ancestor_alive(session_id, self._entries)
            )
            if not in_use:
                continue
            try:
                raw = json.loads((registry_dir / f"{session_id}.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except OSError, ValueError:
                return None
            if not isinstance(raw, dict):
                return None
            for prompt in _extract_prompts(raw):
                if (contract := delegated_session.prompt_own_contract_path(prompt, temp_root)) is not None:
                    active.add(contract.parent)
        self._active_contracts = active
        return active

    def _reclaimable_review_batches(self, temp_root: pathlib.Path) -> set[pathlib.Path] | None:
        if self._review_batches_loaded:
            return self._reclaimable_batches
        self._review_batches_loaded = True
        kept: set[pathlib.Path] = set()
        completed: set[pathlib.Path] = set()
        runs_dir = session_review_storage.directory() / "runs"
        if runs_dir.is_dir():
            for record_path in runs_dir.glob("*.json"):
                try:
                    batch = session_review_storage.read(record_path)
                except FileNotFoundError:
                    continue
                except OSError, ValueError:
                    return None
                items = batch.get("prepared")
                if not isinstance(items, list):
                    continue
                target_set = completed if batch.get("status") in _COMPLETED_BATCH_STATUSES else kept
                for prepared in items:
                    if not isinstance(prepared, dict) or not isinstance(value := prepared.get("work_dir"), str):
                        continue
                    path = pathlib.Path(value)
                    if path.parent == temp_root and path.name.startswith("review-batch-"):
                        target_set.add(path)
        self._reclaimable_batches = completed - kept
        return self._reclaimable_batches

    def automated_reclaimable(self, child: pathlib.Path, temp_root: pathlib.Path) -> tuple[bool, bool]:
        """自動起動の領域として1時間の早期回収を当ててよいかと、登録簿判定かを返す。  pyfltr: allow-comment"""
        if child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-"):
            window, by_registry = self.reclaim_window(child)
            return window == paths.AUTOMATED_SESSION_MAX_AGE_SECONDS, by_registry
        if child.name.startswith("work-contract-"):
            active = self._active_work_contracts(temp_root)
            return active is not None and child not in active, False
        if child.name.startswith("review-batch-"):
            reclaimable = self._reclaimable_review_batches(temp_root)
            return reclaimable is not None and child in reclaimable, False
        return False, False

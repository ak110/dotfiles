"""終わった会話と自動起動の一時領域を、最終更新からの経過時間に応じて回収してよいかを判定する。

手動起動の会話は最終更新から1日、自動起動の会話・作業契約・完了済み振り返り準備は1時間で回収する。
委譲先の`.owner-process`は担当より長く動く主体を記録する場合があるため、登録簿がある会話は登録簿の判定を優先する。
生存を確かめられた委譲元を持つ担当、処理中のAWIを着手した会話、待機中のオーケストレーター、未完了のrun-skillは回収しない。
稼働中の担当の依頼、レーンの記録と報告、終わっていないWIが参照する領域も、後任が引き継ぎ記録や証拠を読むため回収しない。
持ち主を登録簿から引けない作業契約は、起動の途中の担当が使っている場合があるため、早期に回収せず7日の期限に従わせる。
pyfltr: allow-comment
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import re
from collections.abc import Callable, Iterable, Mapping

from agent_toolkit._atk.managed_temp import creation, paths
from agent_toolkit._atk.managed_temp.ownership import marked_owner_alive
from agent_toolkit._atk.wi.constants import (
    WI_ACTIVE_STATES,
    WI_LEASE_KEY,
    WI_OWNER_KEY,
    WI_STATE_PROCESSING,
    WI_STATES,
)
from agent_toolkit._common import (
    delegated_session,
    private_notes,
    process_identity,
    registry_index,
    session_activity,
    session_registry,
    session_review_storage,
    session_state,
    state_paths,
    wi_layout,
)

_FINISHED = session_registry.END_PHASES | session_registry.RELEASED_PHASES
_COMPLETED_BATCH_STATUSES = frozenset({"completed", "resolved"})

SessionAreas = Callable[[], dict[pathlib.Path, str]]


def registered_sessions() -> dict[pathlib.Path, str]:
    try:
        return {creation.session_temp_path(session_id): session_id for session_id in registry_index.conversation_entries()}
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
        phase = session_registry.resolve_conversation(session_id).phase
        if phase in _FINISHED:
            return True, True
        if phase in session_registry.ACTIVE_PHASES:
            return False, True
    marked = marked_owner_alive(area)
    if marked is not None:
        return not marked, False
    return _root_process_alive(recorded().get(area)) is False, False


def _session_alive(session_id: str) -> bool:
    area = creation.find_session_temp(session_id)
    return (
        (area is not None and marked_owner_alive(area) is True)
        or session_registry.resolve_conversation(session_id).phase in session_registry.ACTIVE_PHASES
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


def _wi_records(notes: pathlib.Path) -> tuple[set[str], list[str]]:
    """processingのWIの所有が指す会話IDと、終わっていないWIの全文を返す。

    読めなければ`OSError`か`ValueError`を送出する。  pyfltr: allow-comment
    """
    try:
        notes.stat()
    except FileNotFoundError:
        return set(), []

    def fail(error: OSError) -> None:
        raise error

    sessions: set[str] = set()
    texts: list[str] = []
    for path in wi_layout.iter_entry_paths(notes, legacy_states=WI_STATES, on_error=fail):
        text = path.read_text(encoding="utf-8")
        state, session = _state_and_owner(text)
        if state in WI_ACTIVE_STATES:
            texts.append(text)
        if state == WI_STATE_PROCESSING and session:
            sessions.add(session)
    return sessions, texts


def processing_sessions(notes: pathlib.Path) -> set[str]:
    """processingのWIの所有（`owner`と旧版の`lease`）が指す会話IDを返す。

    読めなければ`OSError`か`ValueError`を送出する。  pyfltr: allow-comment
    """
    return _wi_records(notes)[0]


def _state_and_owner(text: str) -> tuple[str | None, str | None]:
    """frontmatterの`state`と、所有（`owner`か旧版の`lease`）の`session`を行から読む。  pyfltr: allow-comment

    YAMLの解析器は`update-dotfiles`など掃引を呼ぶ起動部分の依存にないため、書き手（`atk wi start-processing`）の形だけを読む。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, None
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
    return top.get("state"), lease.get(WI_LEASE_KEY) or lease.get(WI_OWNER_KEY)


def _areas_for_sessions(sessions: set[str]) -> set[pathlib.Path]:
    return {creation.session_temp_path(session_id) for session_id in sessions} | {
        area for session_id in sessions if (area := creation.find_session_temp(session_id)) is not None
    }


def _strings(value: object) -> list[str]:
    """記録の全ての文字列。本文の欄は記録の状態ごとに置き場所が違うため、欄の名前で選ばない。  pyfltr: allow-comment"""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _document_texts(path: pathlib.Path) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix != ".json":
        return [text]
    try:
        return _strings(json.loads(text))
    except ValueError:
        return [text]


_FOLLOWED_SUFFIXES = frozenset({".json", ".md", ".txt"})


def _referenced_areas(texts: Iterable[str], temp_root: pathlib.Path) -> set[pathlib.Path]:
    """本文が絶対パスで参照する一時領域と、参照先の文書がさらに参照する領域を返す。

    後任への引き継ぎ記録は前任の証拠の領域を指すため、参照先の文書もたどる。
    文書を読めなければ`OSError`を送出する。  pyfltr: allow-comment
    """
    # 一時領域の中に同名のルートを作る試験があるため、重なる一致も拾う。  # pyfltr: allow-comment
    pattern = re.compile(rf"(?=/{re.escape(temp_root.name)}/([A-Za-z0-9_.-]+)((?:/[A-Za-z0-9_.-]+)*))")
    areas: set[pathlib.Path] = set()
    followed: set[pathlib.Path] = set()
    queue = list(texts)
    while queue:
        # Windowsのパスは区切りが`\\`で、引用の中では重なる。  # pyfltr: allow-comment
        for name, rest in pattern.findall(re.sub(r"\\+", "/", queue.pop())):
            if name in {".", ".."}:
                continue
            area = temp_root / name
            areas.add(area)
            document = area / rest.lstrip("/").rstrip(".")
            if document in followed or document.suffix not in _FOLLOWED_SUFFIXES or ".." in document.parts:
                continue
            followed.add(document)
            if document.is_file():
                queue.extend(_document_texts(document))
    return areas


def _record_texts(state_root: pathlib.Path) -> list[str]:
    """レーンの登録と報告、オーケストレーターの契約と状態の全文。読めなければ`OSError`を送出する。  pyfltr: allow-comment"""
    supervisor = state_root / "process-loop" / "supervisor"
    paths_ = [
        *(state_root / "lanes").glob("*/*.json"),
        *(state_root / "lanes").glob("*/reports/*.json"),
        *(supervisor / name for name in ("contract.md", "state.json")),
        *(supervisor / "handoffs").glob("*.md"),
    ]
    texts: list[str] = []
    for path in paths_:
        try:
            texts.extend(_document_texts(path))
        except FileNotFoundError:
            continue
    return texts


def protected_state_sessions() -> set[str]:
    """hook状態を早期回収しない会話（処理中のWIの所有者と、生存する会話から続けられる担当）を返す。

    読めなければ`OSError`か`ValueError`を送出する。  pyfltr: allow-comment
    """
    entries = registry_index.conversation_entries()
    return processing_sessions(private_notes.default_private_notes()) | {
        session_id for session_id in entries if _ancestor_alive(session_id, entries)
    }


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
        self._finished_contracts: set[pathlib.Path] = set()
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
            self._entries = registry_index.conversation_entries()
        except OSError, ValueError:
            # 委譲元を辿れないと、生存する会話が読む委譲先の領域を見分けられないため早期回収を止める。  # pyfltr: allow-comment
            return
        self._registry_ok = True
        self._registered = {creation.session_temp_path(session_id): session_id for session_id in self._entries}
        try:
            leased_ids, wi_texts = _wi_records(private_notes.default_private_notes())
        except OSError, ValueError:
            return
        self._leased = _areas_for_sessions(leased_ids)
        protected_ids, completed_run_skill = session_state.automated_session_records()
        self._protected_ids = protected_ids
        self._completed_run_skill_ids = completed_run_skill
        self._completed_run_skill_areas = _areas_for_sessions(completed_run_skill)
        self._known_sessions = {
            creation.session_temp_path(sid): sid for sid in (*session_state.listed_state_session_ids(), *completed_run_skill)
        }
        if protected_ids is None:
            return
        temp_root = paths.temp_root_path()
        protected_areas = _areas_for_sessions(protected_ids)
        try:
            prompts, finished_contracts = self._requests(temp_root, protected_ids, self._leased | protected_areas)
            referenced = _referenced_areas([*wi_texts, *_record_texts(state_paths.state_dir()), *prompts], temp_root)
        except OSError, ValueError:
            # 参照先を調べ切れないと、後任が読む記録を見分けられないため早期回収を止める。  # pyfltr: allow-comment
            return
        self._protected_areas = protected_areas | referenced
        self._finished_contracts = finished_contracts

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

    def _requests(
        self, temp_root: pathlib.Path, protected_ids: set[str], protected_areas: set[pathlib.Path]
    ) -> tuple[list[str], set[pathlib.Path]]:
        """続きのある担当の依頼の本文と、続きのない担当だけが使った作業契約の領域を返す。

        登録から持ち主を引けない作業契約は、起動の途中の担当が使っている場合があるため、どちらにも含めない。
        pyfltr: allow-comment
        """
        pending_ids = registry_index.pending_conversations()
        registry_dir = session_registry.registry_directory()
        runner = registry_index.runner_conversations()
        texts: list[str] = []
        active: set[pathlib.Path] = set()
        finished: set[pathlib.Path] = set()
        for session_id in self._entries:
            in_use = (
                session_id in pending_ids
                or session_id in protected_ids
                or creation.session_temp_path(session_id) in protected_areas
                or session_registry.resolve_conversation(session_id).phase not in _FINISHED
                or _ancestor_alive(session_id, self._entries)
            )
            raw: object
            if session_id in runner:
                raw = {"prompt": runner[session_id].prompt}
            else:
                try:
                    raw = json.loads((registry_dir / f"{session_id}.json").read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
            if not isinstance(raw, dict):
                raise ValueError(f"登録がJSON objectではない: {session_id}")
            if in_use:
                texts.extend(_strings(raw))
            for prompt in _extract_prompts(raw):
                if (contract := delegated_session.prompt_own_contract_path(prompt, temp_root)) is None:
                    continue
                (active if in_use else finished).add(contract.parent)
                if in_use:
                    with contextlib.suppress(FileNotFoundError):
                        texts.append((contract.parent / "startup-request.md").read_text(encoding="utf-8", errors="replace"))
        return texts, finished - active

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
        self._load()
        if self._protected_areas is None or child in self._protected_areas:
            return False, False
        if child.name.startswith("work-contract-"):
            return child in self._finished_contracts, False
        if child.name.startswith("review-batch-"):
            reclaimable = self._reclaimable_review_batches(temp_root)
            return reclaimable is not None and child in reclaimable, False
        return False, False

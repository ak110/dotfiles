"""更新の前の版の管理サービスが書いた登録簿の記録を作る。  pyfltr: allow-comment

製品は登録簿へ担当の状態を書かない。読む側と取り込みの試験だけが、古い版と同じ形の記録を使う。
"""

from __future__ import annotations

import datetime
import enum
import json
import pathlib
from collections.abc import Sequence
from typing import Any, Literal

import pytest

from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import session_launchers, session_registry
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._common.session_registry import HANDOFF_SUCCESSOR_KEY, LAUNCHER_KEY, _read_payload, registry_lock
from agent_toolkit._common.session_registry_records import (
    CONFIRMED_CONNECTIONS,
    InterruptedTurn,
    InterruptionReason,
    LaunchInfo,
    ReleaseReason,
    interrupted_turns_payload,
    recorded_interrupted_turns,
    recorded_owner_root,
    recorded_server_instance,
    recorded_turn,
    with_interrupted_turn,
)
from agent_toolkit._common.session_registry_state import (
    RELEASED_IDENTITY_KEY,
    RELEASED_RESUME_KEYS,
    released_identity,
    released_source,
)
from agent_toolkit._common.startup_features import StartupProfile


class PublicationState(enum.Enum):
    PENDING_STARTING = (False, "starting")
    PENDING_RUNNING = (False, "running")
    PENDING_COMPLETED = (False, "completed")
    PENDING_FAILED = (False, "failed")
    PENDING_INTERRUPTED = (False, "interrupted")
    RESULT_COMPLETED = (True, "completed")
    RESULT_FAILED = (True, "failed")
    RESULT_INTERRUPTED = (True, "interrupted")

    @property
    def terminal(self) -> bool:
        return self.value[0]

    @property
    def status(self) -> Literal["starting", "running", "completed", "failed", "interrupted"]:
        return self.value[1]

    @classmethod
    def from_status(cls, status: str, *, result_available: bool) -> PublicationState:
        if not isinstance(result_available, bool):
            raise TypeError("result_available must be a bool")
        return cls((result_available, status))


def publish(
    session_id: str,
    *,
    state: PublicationState,
    engine: str = "codex",
    cwd: str = "",
    model: str | None = None,
    effort: str | None = None,
    fast_mode: bool | None = None,
    codex_model_provider: str | None = None,
    codex_subscription_provider: str | None = None,
    codex_state_provider: str | None = None,
    claude_api_env_file: str | None = None,
    gemini_connection: str | None = None,
    claude_connection: str | None = None,
    confirmed_connection: str | None = None,
    claude_role: str | None = None,
    model_type: str | None = None,
    model_override_record: str | None = None,
    launch_kind: Literal["delegate", "explore", "shell", "write"] = "delegate",
    startup_profile: StartupProfile | None = None,
    turn_seq: int = 0,
    launch_info: LaunchInfo | None = None,
    started_at: str | None = None,
    session_updated_at: str | None = None,
    turn_id: str | None = None,
    processes: Sequence[ProcessIdentity] = (),
    interruption: InterruptionReason | None = None,
    launcher_session_id: str | None = None,
    start_observation: str | None = None,
    owner_root_session_id: str | None = None,
    result_contract_recovery_consumed: bool | None = None,
    state_root: pathlib.Path | None = None,
) -> None:
    updated_at = datetime.datetime.now(datetime.UTC).isoformat()
    payload = {
        "version": 2,
        "session_id": session_id,
        "terminal": state.terminal,
        "engine": engine,
        "cwd": cwd,
        "model": model,
        "effort": effort,
        "model_type": model_type,
        "model_override_record": model_override_record,
        "launch_kind": launch_kind,
        "startup_profile": startup_profile,
        "turn_seq": turn_seq,
        "status": state.status,
        "updated_at": updated_at,
    }
    if launch_info is not None:
        payload.update((name, value) for name, value in launch_info.as_kwargs().items() if value is not None)
    if started_at is not None:
        payload["started_at"] = started_at
    if session_updated_at is not None:
        payload["session_updated_at"] = session_updated_at
    if turn_id:
        payload["turn_id"] = turn_id
    if processes:
        payload["processes"] = [process.payload() for process in processes]
    if interruption is not None:
        payload["interruption"] = interruption
    if engine == "codex" and fast_mode is not None:
        payload["fast_mode"] = fast_mode
    if engine == "codex" and codex_model_provider:
        payload["codex_model_provider"] = codex_model_provider
        payload["codex_subscription_provider"] = codex_subscription_provider
    if engine == "codex" and codex_state_provider:
        payload["codex_state_provider"] = codex_state_provider
    if engine == "claude" and claude_api_env_file:
        payload["claude_api_env_file"] = claude_api_env_file
    if engine == "agy" and gemini_connection in ("credits", "payg"):
        payload["gemini_connection"] = gemini_connection
    if engine == "claude" and claude_connection:
        payload["claude_connection"] = claude_connection
        payload["claude_role"] = claude_role
    if engine in ("claude", "codex") and confirmed_connection in CONFIRMED_CONNECTIONS:
        payload["confirmed_connection"] = confirmed_connection
    path = session_registry.registry_directory(state_root) / f"{session_id}.json"
    with registry_lock(session_id, state_root=state_root):
        prior = _read_payload(path)
        if result_contract_recovery_consumed or (
            result_contract_recovery_consumed is None and prior.get("result_contract_recovery_consumed") is True
        ):
            payload["result_contract_recovery_consumed"] = True
        owner_root = owner_root_session_id if owner_root_session_id is not None else recorded_owner_root(prior)
        if owner_root is not None:
            payload["owner_root_session_id"] = owner_root
        instance = _SERVER_INSTANCE
        if instance is not None:
            payload["server_instance"] = instance
        turns = recorded_interrupted_turns(prior)
        if interruption is not None:
            turns = with_interrupted_turn(turns, InterruptedTurn(turn_seq, interruption, instance, updated_at))
        if turns:
            payload["interrupted_turns"] = interrupted_turns_payload(turns)
        launcher = launcher_session_id if launcher_session_id is not None else session_launchers.read_launcher(path)
        if launcher is not None:
            payload[LAUNCHER_KEY] = launcher
        key = session_launchers.START_OBSERVATION_KEY
        observation = prior.get(key) or session_launchers.valid_start_observation(start_observation)
        if observation is not None:
            payload[key] = observation
        if isinstance(handoff := prior.get(HANDOFF_SUCCESSOR_KEY), dict):
            payload[HANDOFF_SUCCESSOR_KEY] = handoff
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")


def release(session_id: str, *, reason: ReleaseReason, state_root: pathlib.Path | None = None) -> None:
    """保持期限の到来か明示の停止で、管理サービスが担当を手放した記録にする。  pyfltr: allow-comment"""
    with registry_lock(session_id, state_root=state_root):
        path = session_registry.registry_directory(state_root) / f"{session_id}.json"
        prior = _read_payload(path)
        payload: dict[str, Any] = {
            "version": 3,
            "session_id": session_id,
            "released_reason": reason,
            "turn_seq": recorded_turn(prior),
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        resolution = session_registry.resolve(session_id, state_root=state_root)
        info = resolution.resume_info or resolution.handoff_info
        if info is not None and info.launch_info.prompt:
            payload["handoff_info"] = released_source(prior)
        if resolution.resume_info is not None:
            key = RELEASED_RESUME_KEYS.get(resolution.resume_info.engine, "resume_info")
            payload[key] = prior.get(key, prior)
        if (instance := recorded_server_instance(prior)) is not None:
            payload["server_instance"] = instance
        if (identity := released_identity(prior)) is not None:
            payload[RELEASED_IDENTITY_KEY] = identity
        if turns := recorded_interrupted_turns(prior):
            payload["interrupted_turns"] = interrupted_turns_payload(turns)
        for key in (LAUNCHER_KEY, HANDOFF_SUCCESSOR_KEY):
            if key in prior:
                payload[key] = prior[key]
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")


def reserve_resume(session_id: str, turn_seq: int, *, state_root: pathlib.Path | None = None) -> None:
    """管理サービスが、終わったturnの再開を予約した記録にする。予約の主はこのプロセスとする。  pyfltr: allow-comment"""
    process = session_registry.owner_process()
    assert process is not None
    path = session_registry.registry_directory(state_root) / f"{session_id}.json"
    payload = _read_payload(path)
    payload["resume_claim"] = {"turn_seq": turn_seq, "processes": [process.payload()]}
    atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")


_SERVER_INSTANCE: str | None = None


def own_as(monkeypatch: pytest.MonkeyPatch, instance: str | None) -> None:
    """この後の登録の書き手を、管理サービス`instance`にする。  pyfltr: allow-comment"""
    monkeypatch.setitem(globals(), "_SERVER_INSTANCE", instance)


def publish_session(session: SessionState, *, launcher: str | None = None, state_root: pathlib.Path | None = None) -> None:
    """担当の今の状態を登録する。  pyfltr: allow-comment"""
    owner = session_registry.owner_process()
    publish(
        session.session_id,
        state=PublicationState.from_status(session.status, result_available=session.result_available),
        engine=session.engine,
        cwd=session.cwd,
        model=session.model,
        effort=session.effort,
        fast_mode=session.fast_mode,
        codex_model_provider=session.codex_model_provider,
        codex_subscription_provider=session.codex_subscription_provider,
        codex_state_provider=session.codex_state_provider,
        claude_api_env_file=session.claude_api_env_file,
        gemini_connection=session.gemini_connection,
        claude_connection=session.claude_connection,
        confirmed_connection=session.confirmed_connection,
        claude_role=session.claude_role,
        model_type=session.model_type,
        model_override_record=session.model_override_record,
        launch_kind=session.launch_kind,
        startup_profile=session.startup_profile,
        turn_seq=session.turn_seq,
        launch_info=LaunchInfo.of(session),
        result_contract_recovery_consumed=session.result_contract_recovery_consumed,
        started_at=session.started_at,
        session_updated_at=session.updated_at,
        turn_id=session.turn_id or None,
        processes=tuple(process for process in (owner, session.executor_process) if process is not None),
        launcher_session_id=session.launcher_session_id or launcher,
        start_observation=session.start_observation,
        state_root=state_root,
    )

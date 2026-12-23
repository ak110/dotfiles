from __future__ import annotations

import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
from collections.abc import Callable, Generator, Sequence
from typing import Any, Literal

from agent_toolkit._common import file_lock, private_directory, registry_forwarding
from agent_toolkit._common import session_launchers as _session_launchers
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity, ProcessPayload, recorded_processes
from agent_toolkit._common.session_registry_records import (
    CONFIRMED_CONNECTIONS,
    OWNER_PROCESSES_EXITED,
    OWNER_SERVER_STOPPED,
    RELEASE_REASONS,
    SESSION_ID_PATTERN,
    ConnectionLabel,
    InterruptedTurn,
    InterruptionReason,
    LaunchInfo,
    ReleaseReason,
    ResumeInfo,
    SessionResolution,
    connection_label,
    interrupted_turns_payload,
    interruption_error,
    optional_model_override_record,
    parse_resume_info,
    payload_server_instances,
    recorded_interrupted_turns,
    recorded_owner_root,
    recorded_server_instance,
    recorded_turn,
    resolve_payload,
    running_ownership,
    validate_session_id,
    with_interrupted_turn,
)
from agent_toolkit._common.session_registry_state import (
    ACTIVE_PHASES,
    END_PHASES,
    RELEASED_IDENTITY_KEY,
    RELEASED_PHASES,
    RELEASED_RESUME_KEYS,
    Phase,
    PublicationState,
    Resolution,
    RunningOwnership,
    released_identity,
    released_source,
)
from agent_toolkit._common.startup_features import StartupProfile
lazy from agent_toolkit._common import agents_db

__all__ = [
    "ACTIVE_PHASES",
    "ConnectionLabel",
    "END_PHASES",
    "OWNER_PROCESSES_EXITED",
    "OWNER_SERVER_STOPPED",
    "RELEASED_PHASES",
    "ResumeInfo",
    "RunningOwnership",
    "connection_label",
    "interruption_error",
    "payload_server_instances",
    "running_ownership",
]

LAUNCHER_KEY = _session_launchers.LAUNCHER_KEY
HANDOFF_SUCCESSOR_KEY = "handoff_successor"
HandoffClaim = Literal["claimed", "started", "busy", "unregistered"]
ReleaseRefusal = Literal["owner_moved", "resume_pending", "server_changed", "turn_changed"]


_OWNER_PROCESS: ProcessIdentity | None = None
_EFFORT_RECEIVER: ProcessIdentity | None = None


def declare_effort_receiver() -> None:
    global _EFFORT_RECEIVER
    _EFFORT_RECEIVER = owner_process()


def owner_process() -> ProcessIdentity | None:
    global _OWNER_PROCESS
    if selected := registry_forwarding.identity():
        return selected.owner
    if _OWNER_PROCESS is None or _OWNER_PROCESS.pid != os.getpid():
        _OWNER_PROCESS = ProcessIdentity.of(os.getpid())
    return _OWNER_PROCESS


_OWNER_SERVER_INSTANCE: str | None = None


def set_owner_server_instance(instance_id: str | None) -> None:
    global _OWNER_SERVER_INSTANCE
    _OWNER_SERVER_INSTANCE = instance_id


def owner_server_instance() -> str | None:
    selected = registry_forwarding.identity()
    return _OWNER_SERVER_INSTANCE if selected is None else selected.server_instance


def effort_receiver() -> ProcessIdentity | None:
    selected = registry_forwarding.identity()
    return _EFFORT_RECEIVER if selected is None else selected.effort_receiver


def owner_process_is_cached() -> bool:
    return registry_forwarding.identity() is not None or _OWNER_PROCESS is not None and _OWNER_PROCESS.pid == os.getpid()


def process_payload(process: ProcessIdentity) -> ProcessPayload:
    return process.payload()


def registry_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return _session_launchers.registry_directory(_state_paths.state_dir() if state_root is None else state_root)


@contextlib.contextmanager
def registry_lock(session_id: str, *, state_root: pathlib.Path | None = None) -> Generator[None]:
    """公開・比較更新・掃引をsession単位で直列化する。登録簿のない7日超の実体だけ掃引が消す。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    directory = registry_directory(state_root) / ".locks"
    directory.mkdir(mode=private_directory.MODE, parents=True, exist_ok=True)
    with (directory / f"{session_id}.lock").open("a+", encoding="utf-8") as handle:
        file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            file_lock.release_lock(handle)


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
    preserve_server_instance: bool = False,
    owner_root_session_id: str | None = None,
    result_contract_recovery_consumed: bool | None = None,
    state_root: pathlib.Path | None = None,
    expected: SessionResolution | None = None,
) -> None:
    forwarded, _result = registry_forwarding.forward("publish", locals())
    if forwarded:
        return
    validate_session_id(session_id)
    if not isinstance(state, PublicationState):
        raise TypeError("state must be a PublicationState")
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
        payload["processes"] = [process_payload(process) for process in processes]

        receiver = effort_receiver()
        if (
            receiver is not None
            and processes[0] == receiver
            and (receiver.pid == os.getpid() or registry_forwarding.identity() is not None)
        ):
            payload["effort_receiver"] = {"version": 1, "process": process_payload(receiver)}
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
    path = registry_directory(state_root) / f"{session_id}.json"
    with registry_lock(session_id, state_root=state_root):
        prior = _read_payload(path)
        if expected is not None and resolve_payload(session_id, prior) != expected:
            return
        if not _proxy_owner_matches(prior, allow_claim=True):
            return
        claim = prior.get("resume_claim")
        if (
            isinstance(claim, dict)
            and (claimed_turn := recorded_turn(claim)) is not None
            and turn_seq <= claimed_turn
            and any(process.exists() for process in recorded_processes(claim))
        ):
            return
        previous_turn = recorded_turn(prior)
        if previous_turn is not None and (previous_turn > turn_seq or prior.get("version") == 3 and previous_turn == turn_seq):
            return
        if launch_info is not None:
            source = released_source(prior)
            if isinstance(source, dict):
                merged = _preserve_launch_info(launch_info, LaunchInfo.from_record(source))
                payload.update((name, value) for name, value in merged.as_kwargs().items() if value is not None)

        if model_override_record is None and (record := optional_model_override_record(prior)) is not None:
            payload["model_override_record"] = record
        if result_contract_recovery_consumed or (
            result_contract_recovery_consumed is None and prior.get("result_contract_recovery_consumed") is True
        ):
            payload["result_contract_recovery_consumed"] = True
        owner_root = owner_root_session_id if owner_root_session_id is not None else recorded_owner_root(prior)
        if owner_root is not None:
            payload["owner_root_session_id"] = owner_root
        instance = prior.get("server_instance") if preserve_server_instance else owner_server_instance()
        if isinstance(instance, str) and instance:
            payload["server_instance"] = instance
        turns = recorded_interrupted_turns(prior)
        if interruption is not None:
            recorded_instance = instance if isinstance(instance, str) and instance else None
            turns = with_interrupted_turn(turns, InterruptedTurn(turn_seq, interruption, recorded_instance, updated_at))
        if turns:
            payload["interrupted_turns"] = interrupted_turns_payload(turns)
        launcher = launcher_session_id if launcher_session_id is not None else _recorded_launcher(path)
        if launcher is not None:
            payload[LAUNCHER_KEY] = launcher
        key = _session_launchers.START_OBSERVATION_KEY
        observation = prior.get(key) or _session_launchers.valid_start_observation(start_observation)
        if observation is not None:
            payload[key] = observation
        if isinstance(handoff := prior.get(HANDOFF_SUCCESSOR_KEY), dict):
            payload[HANDOFF_SUCCESSOR_KEY] = handoff
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")


def _preserve_launch_info(current: LaunchInfo, previous: LaunchInfo) -> LaunchInfo:
    followups = current.followup_prompts
    saved = previous.followup_prompts
    if saved[: len(followups)] == followups:
        followups = saved
    elif followups[: len(saved)] != saved:
        followups = saved + followups
    responses = dict(previous.final_responses)
    responses.update(current.final_responses)
    return dataclasses.replace(
        current,
        label=previous.label or current.label,
        prompt=previous.prompt or current.prompt,
        task_role=previous.task_role or current.task_role,
        created_at=previous.created_at or current.created_at,
        followup_prompts=followups,
        final_responses=tuple(responses.items()),
        effort_history=tuple(dict.fromkeys((*previous.effort_history, *current.effort_history))),
        effort_levels=current.effort_levels or previous.effort_levels,
        launch_preference=previous.launch_preference or current.launch_preference,
        last_model_response_at=current.last_model_response_at or previous.last_model_response_at,
        handoff_predecessor=previous.handoff_predecessor or current.handoff_predecessor,
        preferred_codex_quota=previous.preferred_codex_quota or current.preferred_codex_quota,
        model_output_observed=previous.model_output_observed or current.model_output_observed,
    )


_recorded_launcher = _session_launchers.read_launcher


def claim_resume(session_id: str, turn_seq: int, *, state_root: pathlib.Path | None = None) -> bool:
    """同じ終了turnの再開を1プロセスだけに予約し、ロックは起動前に解放する。

    元の終了状態は予約中も保持する。予約したプロセスが消失した場合は次の再開が予約を取得できる。
    登録を持たないローカル保持状態は、既存のManager内の再開排他を使う。
    """
    forwarded, result = registry_forwarding.forward("claim_resume", locals())
    if forwarded:
        return bool(result)
    validate_session_id(session_id)
    with registry_lock(session_id, state_root=state_root):
        # runnerの担当に取り込んだ会話を、こちらで別に再開しない。  # pyfltr: allow-comment
        if agents_db.seat(session_id, state_root) is not None:
            return False
        resolution = resolve(session_id, state_root=state_root)
        if resolution.phase in {*ACTIVE_PHASES, Phase.UNREADABLE}:
            return False
        if resolution.recorded_turn_seq is not None and resolution.recorded_turn_seq != turn_seq:
            return False
        path = registry_directory(state_root) / f"{session_id}.json"
        payload = _read_payload(path)
        if not payload:
            return True
        claim = payload.get("resume_claim")
        if isinstance(claim, dict) and any(process.exists() for process in recorded_processes(claim)):
            return False
        process = owner_process()
        if process is None:
            raise RuntimeError("再開を所有するプロセスの識別を取得できない")
        payload["resume_claim"] = {"turn_seq": turn_seq, "processes": [process_payload(process)]}
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
        return True


def transfer_owner(
    session_id: str,
    expected_owner: tuple[str | None, int | None],
    new_owner: ProcessIdentity,
    new_server_instance: str,
    *,
    state_root: pathlib.Path | None = None,
) -> bool:
    forwarded, result = registry_forwarding.forward("transfer_owner", locals())
    if forwarded:
        return bool(result)
    validate_session_id(session_id)
    validate_session_id(new_server_instance)
    if not isinstance(new_owner, ProcessIdentity):
        raise TypeError("新しい所有者のプロセス識別が不正です")
    with registry_lock(session_id, state_root=state_root):
        path = registry_directory(state_root) / f"{session_id}.json"
        payload = _read_payload(path)
        if payload.get("version") != 2 or expected_owner != (
            recorded_server_instance(payload),
            recorded_turn(payload),
        ):
            return False
        processes = recorded_processes(payload)
        payload["processes"] = [process_payload(new_owner), *(process_payload(item) for item in processes[1:])]
        payload["server_instance"] = new_server_instance
        payload["effort_receiver"] = {"version": 1, "process": process_payload(new_owner)}
        payload["updated_at"] = datetime.datetime.now(datetime.UTC).isoformat()
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
        return True


def release_resume_claim(session_id: str, turn_seq: int, *, state_root: pathlib.Path | None = None) -> None:
    forwarded, _result = registry_forwarding.forward("release_resume_claim", locals())
    if forwarded:
        return
    validate_session_id(session_id)
    with registry_lock(session_id, state_root=state_root):
        path = registry_directory(state_root) / f"{session_id}.json"
        payload = _read_payload(path)
        claim = payload.get("resume_claim")
        if isinstance(claim, dict) and claim.get("turn_seq") == turn_seq and recorded_processes(claim) == (owner_process(),):
            payload.pop("resume_claim")
            atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)


def resolve(
    session_id: str,
    *,
    state_root: pathlib.Path | None = None,
    load_payload: Callable[[pathlib.Path], object] | None = None,
    include_recorded_at: bool = False,
) -> SessionResolution:
    """再起動をまたぐsessionの状態を登録簿だけから解決する。  pyfltr: allow-comment

    statusline向けの状態ファイルは書き込み主体を特定できる処理でしか作られないため、入力にしない。
    終了の記録がない`running`は別プロセスが実行中の可能性を否定できないため、記録した全プロセスの消失を確かめた時だけ中断と解決し、
    プロセスの識別を持たない旧記録は実行中とする。
    `MISSING`・`RELEASED`は所有側の解放のほか7日の掃引でも生じ、終了結果の有無とは独立するため、呼び出し側は結果の有無を結果ファイルで判定する。
    """
    validate_session_id(session_id)
    if agents_db.is_agent_id(session_id):
        return _resolve_runner_agent(session_id, state_root)
    path = registry_directory(state_root) / f"{session_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) if load_payload is None else load_payload(path)
    except FileNotFoundError:
        return SessionResolution(Resolution.MISSING)
    except OSError, UnicodeError, json.JSONDecodeError:
        return SessionResolution(Resolution.UNREADABLE)
    resolution = resolve_payload(session_id, payload)
    if include_recorded_at and isinstance(payload, dict) and isinstance(updated_at := payload.get("updated_at"), str):
        return dataclasses.replace(resolution, recorded_at=updated_at)
    return resolution


def resolve_conversation(
    session_id: str, *, state_root: pathlib.Path | None = None, include_recorded_at: bool = False
) -> SessionResolution:
    """会話のIDから、どちらの側の担当の状態も解決する。会話を再開する処理では使わない。  pyfltr: allow-comment

    runnerの担当は会話のIDでは登録簿に現れない。`resolve`で解決すると、管理サービスが同じ会話を別に再開できてしまう。
    取り込んだ会話の登録には、管理サービスが手放した時の「停止」が残るため、登録より担当の状態を優先する。
    手放してから担当か後任が決まるまでは、起動を予約したプロセスが生きている間、手放す前と同じ「終了」とする。
    """
    payload: object = None

    def load(path: pathlib.Path) -> object:
        nonlocal payload
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload

    # 登録を先に読む。担当を足してから登録に後任を書くため、逆の順では取り込みの途中を見落とす。  # pyfltr: allow-comment
    resolution = resolve(session_id, state_root=state_root, load_payload=load, include_recorded_at=include_recorded_at)
    if (agent_id := agents_db.seat(session_id, state_root)) is not None:
        return _resolve_runner_agent(agent_id, state_root)
    if resolution.phase is Phase.STOPPED and isinstance(payload, dict) and _handoff_pending(payload):
        return dataclasses.replace(resolution, state=Resolution.TERMINAL, released_reason=None, released_at=None)
    return resolution


def _resolve_runner_agent(agent_id: str, state_root: pathlib.Path | None) -> SessionResolution:
    """runnerで動く担当は登録簿に書かれないため、同じ形の解決結果をDBの状態から返す。  pyfltr: allow-comment"""
    if not agents_db.exists(state_root):
        return SessionResolution(Resolution.MISSING)
    with agents_db.connect(state_root) as connection:
        selected = agents_db.agent(connection, agent_id)
        if selected is None:
            return SessionResolution(Resolution.MISSING)
        row = agents_db.public_row(connection, selected)
        state = (
            Resolution.RELEASED
            if selected["state"] == "closed"
            else Resolution.RUNNING
            if agents_db.working(connection, selected)
            else Resolution.TERMINAL
        )
    return SessionResolution(
        state,
        parse_resume_info(row),
        released_reason="stopped" if state is Resolution.RELEASED else None,
        released_at=selected["updated_at"] if state is Resolution.RELEASED else None,
        recorded_turn_seq=row["turn_seq"],
        owner_root_session_id=selected["owner_root"],
        recorded_at=selected["updated_at"],
    )


def release(
    session_id: str,
    *,
    reason: ReleaseReason,
    state_root: pathlib.Path | None = None,
    expected_owner: tuple[str | None, int | None] | None = None,
    orphaned: bool = False,
    unheld_since: str | None = None,
) -> bool:
    arguments = locals()
    if unheld_since is None:
        arguments.pop("unheld_since")
    if not orphaned:
        arguments.pop("orphaned")
    forwarded, result = registry_forwarding.forward("release", arguments)
    if forwarded:
        return bool(result)
    validate_session_id(session_id)
    if reason not in RELEASE_REASONS:
        raise ValueError(f"invalid release reason: {reason}")
    with registry_lock(session_id, state_root=state_root):
        path = registry_directory(state_root) / f"{session_id}.json"
        prior_payload = _read_payload(path)
        if (
            release_refusal(session_id, prior_payload, state_root=state_root, expected_owner=expected_owner, orphaned=orphaned)
            is not None
        ):
            return False
        payload: dict[str, Any] = {
            "version": 3,
            "session_id": session_id,
            "released_reason": reason,
            "turn_seq": recorded_turn(prior_payload),
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        launcher = _recorded_launcher(path)
        resolution = resolve(session_id, state_root=state_root)
        if unheld_since is not None:
            if (
                prior_payload.get("updated_at") != unheld_since
                or resolution.phase is not Phase.RUNNING
                or resolution.live_executors
                or resolution.owner_process != owner_process()
            ):
                return False
            prior_payload = dict(prior_payload, status="interrupted", terminal=True)
        if orphaned and resolution.phase is Phase.INFERRED_END:
            prior_payload = dict(prior_payload, status="interrupted", terminal=True, interruption=OWNER_PROCESSES_EXITED)
        info = resolution.resume_info or resolution.handoff_info
        if info is not None and info.launch_info.prompt:
            payload["handoff_info"] = released_source(prior_payload)
        if resolution.resume_info is not None:
            key = RELEASED_RESUME_KEYS.get(resolution.resume_info.engine, "resume_info")
            payload[key] = prior_payload.get(key, prior_payload)
        instance = recorded_server_instance(prior_payload)
        if instance is not None:
            payload["server_instance"] = instance
        if (identity := released_identity(prior_payload)) is not None:
            payload[RELEASED_IDENTITY_KEY] = identity
        turns = recorded_interrupted_turns(prior_payload)
        if orphaned and resolution.phase is Phase.INFERRED_END and resolution.recorded_turn_seq is not None:
            turns = with_interrupted_turn(
                turns, InterruptedTurn(resolution.recorded_turn_seq, OWNER_PROCESSES_EXITED, instance, payload["updated_at"])
            )
        if turns:
            payload["interrupted_turns"] = interrupted_turns_payload(turns)
        if launcher is not None:
            payload[LAUNCHER_KEY] = launcher
        if isinstance(handoff := prior_payload.get(HANDOFF_SUCCESSOR_KEY), dict):
            payload[HANDOFF_SUCCESSOR_KEY] = handoff
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")
        return True


def release_refusal(
    session_id: str,
    payload: dict[str, Any] | None = None,
    *,
    state_root: pathlib.Path | None = None,
    expected_owner: tuple[str | None, int | None] | None = None,
    orphaned: bool = False,
) -> ReleaseRefusal | None:
    """`release`が登録を解放しない原因を返す。  pyfltr: allow-comment

    `release`は登録ロックの中で読んだ`payload`を渡す。拒否を受けた側は`payload`を省いて登録を読み直し、
    同じ照合で原因を呼び出し元へ示す。所有の照合は`registry_forwarding`に束ねた所有者で行う。
    """
    if payload is None:
        validate_session_id(session_id)
        payload = _read_payload(registry_directory(state_root) / f"{session_id}.json")
    if not orphaned and not _proxy_owner_matches(payload):
        return "owner_moved"
    resolution = resolve_payload(session_id, payload)
    if resolution.phase is Phase.RESUMING:
        return "resume_pending"
    if expected_owner is not None and expected_owner[0] != recorded_server_instance(payload):
        return "server_changed"
    if expected_owner is not None and expected_owner[1] != recorded_turn(payload):
        return "turn_changed"
    if orphaned:
        from agent_toolkit._common import status_reader

        if expected_owner is None or not status_reader.no_live_writer(session_id, resolution, state_root):
            return "owner_moved"
    return None


def handoff_successor(session_id: str, *, state_root: pathlib.Path | None = None) -> str | None:
    """前任の登録から、起動を確定した後任のIDを返す。予約中・未記録・読めない登録は後任なしとする。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    return _started_successor(_read_payload(registry_directory(state_root) / f"{session_id}.json"))


def claim_handoff(predecessor: str, *, state_root: pathlib.Path | None = None) -> tuple[HandoffClaim, str | None]:
    """同じ前任の後任起動を1件に限る予約を取る。  pyfltr: allow-comment

    確定済みなら`("started", 後任ID)`、別のプロセスが予約中なら`("busy", None)`を返す。
    登録のない前任は記録先がないため`("unregistered", None)`を返し、予約しない。
    予約は起動中に登録ロックを保持せずに直列化するためのもので、予約したプロセスが消失すれば次の要求が取り直せる。
    runnerへの取り込みも、管理サービスに会話を手放させる前に同じ予約を取り、途中の「停止」を担当の終わりと取り違えさせない。
    予約と確定は前任の登録に置き、公開・解放で登録を置き換えても引き継ぐため、管理サービスの名前空間をまたいで同じ判定になる。
    2026-11-29、交代の確定を会話のメモリーだけで判定していたため、同じ前任から後任が2件起動した。
    """
    validate_session_id(predecessor)
    with registry_lock(predecessor, state_root=state_root):
        path = registry_directory(state_root) / f"{predecessor}.json"
        payload = _read_payload(path)
        if not payload:
            return "unregistered", None
        if (successor := _started_successor(payload)) is not None:
            return "started", successor
        # runnerの担当に取り込んだ会話の後任を、こちらで別に起動しない。  # pyfltr: allow-comment
        if _handoff_pending(payload) or agents_db.seat(predecessor, state_root) is not None:
            return "busy", None
        process = owner_process()
        payload[HANDOFF_SUCCESSOR_KEY] = {
            "state": "pending",
            "processes": [process_payload(process)] if process is not None else [],
            "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
        return "claimed", None


def finish_handoff(predecessor: str, successor: str | None, *, state_root: pathlib.Path | None = None) -> str | None:
    """予約の結果を前任の登録へ記録し、確定した後任のIDを返す。  pyfltr: allow-comment

    `successor`が`None`なら、後任を起動しなかった失敗として予約を外し、次の要求に起動を許す。
    先に確定した後任があればそれを保ち、そのIDを返す。
    """
    validate_session_id(predecessor)
    if successor is not None:
        validate_session_id(successor)
    with registry_lock(predecessor, state_root=state_root):
        path = registry_directory(state_root) / f"{predecessor}.json"
        payload = _read_payload(path)
        if not payload:
            return successor
        if (existing := _started_successor(payload)) is not None:
            return existing
        if successor is None:
            if payload.pop(HANDOFF_SUCCESSOR_KEY, None) is not None:
                atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)
            return None
        _write_successor(path, payload, successor)
        return successor


def mark_adopted(session_id: str, agent_id: str, *, state_root: pathlib.Path | None = None) -> None:
    """runnerの担当に取り込んだ会話へ、担当を後任として残す。登録のロックの中で呼ぶ。  pyfltr: allow-comment

    取り込みを知らない版の管理サービスは、担当のDBを見ないが、後任のある会話への追送と交代は断る。
    """
    path = registry_directory(state_root) / f"{session_id}.json"
    if payload := _read_payload(path):
        _write_successor(path, payload, agent_id)


def _write_successor(path: pathlib.Path, payload: dict[str, Any], successor: str) -> None:
    payload[HANDOFF_SUCCESSOR_KEY] = {
        "state": "started",
        "session_id": successor,
        "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n", fsync=True)


def handed_off(session_id: str, *, state_root: pathlib.Path | None = None) -> bool:
    """後任を確定したか、生きているプロセスが後任の起動を予約しているかを返す。  pyfltr: allow-comment"""
    validate_session_id(session_id)
    payload = _read_payload(registry_directory(state_root) / f"{session_id}.json")
    return _started_successor(payload) is not None or _handoff_pending(payload)


def _handoff_pending(payload: dict[str, Any]) -> bool:
    entry = payload.get(HANDOFF_SUCCESSOR_KEY)
    return isinstance(entry, dict) and any(process.exists() for process in recorded_processes(entry))


def _started_successor(payload: dict[str, Any]) -> str | None:
    entry = payload.get(HANDOFF_SUCCESSOR_KEY)
    if not isinstance(entry, dict) or entry.get("state") != "started":
        return None
    successor = entry.get("session_id")
    return successor if isinstance(successor, str) and SESSION_ID_PATTERN.fullmatch(successor) else None


def record_interrupted_turn(
    session_id: str, *, turn_seq: int, reason: InterruptionReason, state_root: pathlib.Path | None = None
) -> None:
    forwarded, _result = registry_forwarding.forward("record_interrupted_turn", locals())
    if forwarded:
        return
    validate_session_id(session_id)
    with registry_lock(session_id, state_root=state_root):
        path = registry_directory(state_root) / f"{session_id}.json"
        payload = _read_payload(path)
        if not _proxy_owner_matches(payload):
            return
        if payload.get("version") != 2 or payload.get("terminal") is not True or payload.get("turn_seq") != turn_seq:
            return
        payload["interruption"] = reason
        payload["interrupted_turns"] = interrupted_turns_payload(
            with_interrupted_turn(
                recorded_interrupted_turns(payload),
                InterruptedTurn(
                    turn_seq, reason, recorded_server_instance(payload), datetime.datetime.now(datetime.UTC).isoformat()
                ),
            )
        )
        atomic_write(path, json.dumps(payload, ensure_ascii=False) + "\n")


def _proxy_owner_matches(payload: dict[str, Any], *, allow_claim: bool = False) -> bool:
    """移譲後の旧writerを、保存と同じ登録ロックの中で拒否する。"""
    identity = registry_forwarding.identity()
    if identity is None or not payload:
        return True
    if allow_claim and isinstance(claim := payload.get("resume_claim"), dict) and identity.owner in recorded_processes(claim):
        return True
    instance = recorded_server_instance(payload)
    if instance is not None and instance != identity.server_instance:
        return False
    processes = recorded_processes(payload)
    return not processes or identity.owner is not None and processes[0].compatible_with(identity.owner)


def _read_payload(path: pathlib.Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}

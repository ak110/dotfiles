"""セッション登録簿の記録を読み、解決結果と再開情報へ変換する。  pyfltr: allow-comment

書き込みとロックは`session_registry`が持ち、ここは記録の内容だけから値を導く。
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Literal, Protocol, TypedDict

from agent_toolkit._common import reclaim_records
from agent_toolkit._common.process_identity import ProcessIdentity, recorded_processes
from agent_toolkit._common.session_registry_state import (
    ACTIVE_PHASES,
    RELEASED_INFO_KEYS,
    RELEASED_RESUME_KEYS,
    Phase,
    Resolution,
    RunningOwnership,
)
from agent_toolkit._common.startup_features import StartupProfile

SESSION_ID_PATTERN = re.compile(r"^[0-9A-Za-z_-]+$")


STATUSES = frozenset({"starting", "running", "completed", "failed", "interrupted"})


ReleaseReason = Literal["retention_expired", "stopped"]


RELEASE_REASONS: frozenset[str] = frozenset({"retention_expired", "stopped"})


InterruptionReason = Literal["owner_processes_exited", "owner_server_stopped"]


OWNER_PROCESSES_EXITED: InterruptionReason = "owner_processes_exited"


OWNER_SERVER_STOPPED: InterruptionReason = "owner_server_stopped"


_AFTER_COLLECTION = (
    "; once this result has been collected the session is not resumed automatically, "
    "so call send_message with the same session_id to continue it"
)


INTERRUPTION_MESSAGES: dict[str, str] = {
    OWNER_PROCESSES_EXITED: (
        "the owning agents_server exited without publishing the terminal state, and no process running the turn remains"
        + _AFTER_COLLECTION
    ),
    OWNER_SERVER_STOPPED: (
        "the owning agents_server stopped while the turn was running and published it as interrupted" + _AFTER_COLLECTION
    ),
}


INTERRUPTED_TURNS_LIMIT = 16
"""登録簿が保持する中断turnの履歴の件数。新しい順に保ち、超えた古い要素は参照ごと失う。"""


ConnectionLabel = Literal["subscription", "credits", "payg", "unknown"]


CONFIRMED_CONNECTIONS: tuple[ConnectionLabel, ...] = ("subscription", "credits", "payg")


class ConnectionRecord(Protocol):
    @property
    def engine(self) -> str: ...
    @property
    def gemini_connection(self) -> str | None: ...
    @property
    def claude_connection(self) -> str | None: ...
    @property
    def confirmed_connection(self) -> str | None: ...


def connection_label(record: ConnectionRecord) -> ConnectionLabel:
    """課金の接続の種別。確かめた記録がなければ`unknown`とする。  pyfltr: allow-comment

    agyは、サブスクリプションの時だけ接続を記録せずに起動する。
    """
    recorded = record.confirmed_connection
    if record.engine == "agy":
        recorded = record.gemini_connection or "subscription"
    elif record.engine == "claude" and record.claude_connection != "inherit":
        recorded = record.claude_connection
    return next((kind for kind in CONFIRMED_CONNECTIONS if kind == recorded), "unknown")


def interruption_error(reason: InterruptionReason) -> dict[str, str]:
    return {"message": INTERRUPTION_MESSAGES[reason], "interruptionReason": reason}


@dataclasses.dataclass(frozen=True)
class LaunchInfo:
    label: str = ""
    prompt: str = ""
    explicit_role_model: bool | None = None
    task_role: str | None = None

    created_at: str | None = None
    followup_prompts: tuple[str, ...] = ()
    final_responses: tuple[tuple[int, str], ...] = ()
    terminal_error: str | None = None
    effort_history: tuple[tuple[str, str, str, str], ...] = ()
    effort_levels: tuple[str, ...] = ()
    launch_preference: dict[str, Any] | None = None
    last_model_response_at: str | None = None
    handoff_predecessor: str | None = None
    preferred_codex_quota: dict[str, Any] | None = None
    model_output_observed: bool = False

    @classmethod
    def of(cls, source: object) -> LaunchInfo:
        return cls(**{field.name: getattr(source, field.name) for field in dataclasses.fields(cls)})

    @classmethod
    def from_record(cls, payload: dict[str, Any]) -> LaunchInfo:
        """JSONの登録簿の列（list）と、runnerの記録の列（tuple）の両方を読む。  pyfltr: allow-comment"""
        values = {
            field.name: payload[field.name] for field in dataclasses.fields(cls) if isinstance(payload.get(field.name), str)
        }
        for name in (
            "followup_prompts",
            "final_responses",
            "effort_history",
            "effort_levels",
            "explicit_role_model",
            "launch_preference",
            "preferred_codex_quota",
            "model_output_observed",
        ):
            values.pop(name, None)
        followups = payload.get("followup_prompts", [])
        responses = payload.get("final_responses", [])
        history = payload.get("effort_history", [])
        levels = payload.get("effort_levels", [])
        preference = payload.get("launch_preference")
        quota = payload.get("preferred_codex_quota")
        return cls(
            **values,
            launch_preference=preference if isinstance(preference, dict) else None,
            preferred_codex_quota=quota if isinstance(quota, dict) else None,
            explicit_role_model=payload["explicit_role_model"]
            if isinstance(payload.get("explicit_role_model"), bool)
            else None,
            model_output_observed=payload.get("model_output_observed") is True,
            effort_history=tuple(
                (item[0], item[1], item[2], item[3])
                for item in history
                if isinstance(item, (list, tuple)) and len(item) == 4 and all(isinstance(value, str) for value in item)
            )
            if isinstance(history, (list, tuple))
            else (),
            effort_levels=tuple(item for item in levels if isinstance(item, str)) if isinstance(levels, (list, tuple)) else (),
            followup_prompts=tuple(item for item in followups if isinstance(item, str))
            if isinstance(followups, (list, tuple))
            else (),
            final_responses=tuple(
                (item[0], item[1])
                for item in responses
                if isinstance(item, (list, tuple))
                and len(item) == 2
                and isinstance(item[0], int)
                and not isinstance(item[0], bool)
                and isinstance(item[1], str)
            )
            if isinstance(responses, (list, tuple))
            else (),
        )

    def as_kwargs(self) -> dict[str, Any]:
        return {field.name: getattr(self, field.name) for field in dataclasses.fields(self)}

    def apply_to(self, target: object) -> None:
        for name, value in self.as_kwargs().items():
            if value is not None:
                setattr(target, name, value)


@dataclasses.dataclass(frozen=True)
class ResumeInfo:
    engine: str
    cwd: str
    model: str | None
    effort: str | None
    model_type: str | None
    launch_kind: Literal["delegate", "explore", "shell", "write"]
    turn_seq: int
    status: Literal["starting", "running", "completed", "failed", "interrupted"]
    launch_info: LaunchInfo = LaunchInfo()
    model_override_record: str | None = None

    started_at: str | None = None
    session_updated_at: str | None = None
    # 最後に公開した時点のturnを表すengine固有の識別子（Codexのturn id）。
    # 再起動後に残存記録の終了を委譲先CLIの記録と照らすために使う。項目を持たない記録とCodex以外では`None`とする。
    turn_id: str | None = None
    fast_mode: bool | None = None
    codex_model_provider: str | None = None
    codex_subscription_provider: str | None = None
    codex_state_provider: str | None = None
    claude_api_env_file: str | None = None
    gemini_connection: str | None = None
    claude_connection: str | None = None
    confirmed_connection: str | None = None
    claude_role: str | None = None
    result_contract_recovery_consumed: bool = False
    startup_profile: StartupProfile | None = None

    def connection_fields(self) -> dict[str, Any]:
        """記録から同じ接続の状態を作り直すための項目。  pyfltr: allow-comment"""
        return {
            "codex_model_provider": self.codex_model_provider,
            "codex_subscription_provider": self.codex_subscription_provider,
            "codex_state_provider": self.codex_state_provider,
            "claude_api_env_file": self.claude_api_env_file,
            "gemini_connection": self.gemini_connection,
            "claude_connection": self.claude_connection,
            "confirmed_connection": self.confirmed_connection,
            "claude_role": self.claude_role,
        }

    def resume_fields(self) -> dict[str, Any]:
        """終わった会話の再開の状態を記録から作り直すための、turnの結果によらない項目。  pyfltr: allow-comment"""
        return {
            "cwd": self.cwd,
            "model": self.model,
            "effort": self.effort,
            "engine": self.engine,
            "fast_mode": self.fast_mode,
            **self.connection_fields(),
            "model_type": self.model_type,
            "model_override_record": self.model_override_record,
            "launch_kind": self.launch_kind,
            "startup_profile": self.startup_profile,
            **self.launch_info.as_kwargs(),
            "started_at": self.started_at,
            "updated_at": self.session_updated_at,
            "result_contract_recovery_consumed": self.result_contract_recovery_consumed,
        }


@dataclasses.dataclass(frozen=True)
class InterruptedTurn:
    turn_seq: int
    reason: InterruptionReason
    server_instance: str | None
    at: str


@dataclasses.dataclass(frozen=True)
class SessionResolution:
    state: Resolution
    resume_info: ResumeInfo | None = None

    released_reason: ReleaseReason | None = None
    released_at: str | None = None

    interruption: InterruptionReason | None = None

    inferred_terminal: bool = False
    handoff_info: ResumeInfo | None = None

    server_instance: str | None = None

    recorded_turn_seq: int | None = None

    interrupted_turns: tuple[InterruptedTurn, ...] = ()
    # 記録プロセス。`processes`の先頭が所有サーバー、以降が委譲先CLIである。項目を持たない記録では空とする。
    owner_process: ProcessIdentity | None = None
    executor_processes: tuple[ProcessIdentity, ...] = ()
    # `running`の記録で、解決の時点で実在した委譲先CLI。終了の記録では照会しないため空とする。
    live_executors: tuple[ProcessIdentity, ...] = ()

    owner_root_session_id: str | None = None
    resume_pending: bool = False
    recorded_at: str | None = None

    @property
    def phase(self) -> Phase:
        if self.resume_pending:
            return Phase.RESUMING
        match self.state:
            case Resolution.RUNNING:
                return Phase.RUNNING
            case Resolution.TERMINAL:
                return Phase.INFERRED_END if self.inferred_terminal else Phase.ENDED
            case Resolution.RELEASED:
                return Phase.STOPPED if self.released_reason == "stopped" else Phase.EXPIRED
            case Resolution.MISSING:
                return Phase.MISSING
            case Resolution.UNREADABLE:
                return Phase.UNREADABLE


def running_ownership(resolution: SessionResolution, *, writer_alive: bool) -> RunningOwnership | None:
    if resolution.phase not in ACTIVE_PHASES:
        return None
    if writer_alive:
        return RunningOwnership.OWNED
    return RunningOwnership.OWNER_LOST if resolution.live_executors else RunningOwnership.ORPHANED


def recorded_turn(payload: dict[str, Any]) -> int | None:
    value = payload.get("turn_seq")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    for key in RELEASED_INFO_KEYS:
        nested = payload.get(key)
        if isinstance(nested, dict):
            value = nested.get("turn_seq")
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def resolve_payload(session_id: str, payload: Any) -> SessionResolution:
    if (
        not isinstance(payload, dict)
        or payload.get("session_id") != session_id
        or not isinstance(payload.get("updated_at"), str)
    ):
        return SessionResolution(Resolution.UNREADABLE)
    if payload.get("version") == 3:
        reason = payload.get("released_reason")
        if reason not in RELEASE_REASONS:
            return SessionResolution(Resolution.UNREADABLE)
        info = None
        resume: Any = None
        for engine, key in (*RELEASED_RESUME_KEYS.items(), (None, "resume_info")):
            resume = payload.get(key)
            if isinstance(resume, dict) and engine in (None, resume.get("engine")):
                info = parse_resume_info(resume)
                if info is not None:
                    break
        handoff = payload.get("handoff_info")
        nested = handoff if isinstance(handoff, dict) else resume if isinstance(resume, dict) else {}
        return with_resume_claim(
            payload,
            SessionResolution(
                Resolution.RELEASED,
                info,
                released_reason=reason,
                released_at=payload["updated_at"],
                handoff_info=parse_resume_info(handoff) if isinstance(handoff, dict) else None,
                server_instance=recorded_server_instance(payload),
                recorded_turn_seq=recorded_turn(payload),
                interrupted_turns=recorded_interrupted_turns(payload),
                owner_root_session_id=recorded_owner_root(payload) or recorded_owner_root(nested),
            ),
        )
    if payload.get("version") != 2 or not isinstance(payload.get("terminal"), bool):
        return SessionResolution(Resolution.UNREADABLE)
    info = parse_resume_info(payload)
    if info is None:
        return SessionResolution(Resolution.UNREADABLE)
    instance = recorded_server_instance(payload)
    turns = recorded_interrupted_turns(payload)
    processes = recorded_processes(payload)
    owner = processes[0] if processes else None
    executors = processes[1:]
    owner_root = recorded_owner_root(payload)
    if isinstance(payload.get("resume_claim"), dict):
        pending = with_resume_claim(
            payload,
            SessionResolution(
                Resolution.TERMINAL if payload["terminal"] else Resolution.RUNNING,
                info,
                server_instance=instance,
                recorded_turn_seq=recorded_turn(payload),
                interrupted_turns=turns,
                owner_root_session_id=owner_root,
            ),
        )
        if pending.resume_pending:
            return pending
    if payload["terminal"]:
        interruption = payload.get("interruption")
        return with_resume_claim(
            payload,
            SessionResolution(
                Resolution.TERMINAL,
                info,
                interruption=interruption if interruption in INTERRUPTION_MESSAGES else None,
                server_instance=instance,
                recorded_turn_seq=recorded_turn(payload),
                interrupted_turns=turns,
                owner_process=owner,
                executor_processes=executors,
                owner_root_session_id=owner_root,
            ),
        )
    # 起点が終了しても回収待ちの子孫が残る委譲先CLIは、停止の再試行で回収するまで生存中として扱い、
    # 終了の推定と公開を止める（停止側は`recorded_process.stop_recorded_executor`）。
    alive = [process for process in processes if process.exists() or reclaim_records.pending(process.pid, process.create_time)]
    if processes and not alive:
        return SessionResolution(
            Resolution.TERMINAL,
            dataclasses.replace(info, status="interrupted"),
            interruption=OWNER_PROCESSES_EXITED,
            inferred_terminal=True,
            server_instance=instance,
            recorded_turn_seq=recorded_turn(payload),
            interrupted_turns=turns,
            owner_process=owner,
            executor_processes=executors,
            owner_root_session_id=owner_root,
        )
    return SessionResolution(
        Resolution.RUNNING,
        info,
        server_instance=instance,
        recorded_turn_seq=recorded_turn(payload),
        interrupted_turns=turns,
        owner_process=owner,
        executor_processes=executors,
        live_executors=tuple(process for process in executors if process in alive),
        owner_root_session_id=owner_root,
    )


def with_resume_claim(payload: dict[str, Any], resolution: SessionResolution) -> SessionResolution:
    claim = payload.get("resume_claim")
    info = resolution.resume_info or resolution.handoff_info
    if not isinstance(claim, dict) or info is None or recorded_turn(claim) != info.turn_seq:
        return resolution
    claimed = recorded_processes(claim)
    if not claimed or not any(process.exists() for process in claimed):
        return resolution
    return dataclasses.replace(
        resolution,
        state=Resolution.RUNNING,
        resume_info=dataclasses.replace(info, status="starting", turn_seq=info.turn_seq + 1),
        owner_process=claimed[0],
        inferred_terminal=False,
        interruption=None,
        resume_pending=True,
    )


def payload_server_instances(payload: dict[str, Any]) -> set[str]:
    instances = {turn.server_instance for turn in recorded_interrupted_turns(payload) if turn.server_instance}
    if (instance := recorded_server_instance(payload)) is not None:
        instances.add(instance)
    return instances


def recorded_owner_root(payload: dict[str, Any]) -> str | None:
    value = payload.get("owner_root_session_id")
    return value if isinstance(value, str) and SESSION_ID_PATTERN.fullmatch(value) else None


def recorded_server_instance(payload: dict[str, Any]) -> str | None:
    value = payload.get("server_instance")
    return value if isinstance(value, str) and SESSION_ID_PATTERN.fullmatch(value) else None


def recorded_interrupted_turns(payload: dict[str, Any]) -> tuple[InterruptedTurn, ...]:
    entries = payload.get("interrupted_turns")
    if not isinstance(entries, list):
        return ()
    turns: list[InterruptedTurn] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        turn_seq = entry.get("turn_seq")
        reason = entry.get("reason")
        instance = entry.get("server_instance")
        at = entry.get("at")
        if (
            isinstance(turn_seq, int)
            and not isinstance(turn_seq, bool)
            and reason in INTERRUPTION_MESSAGES
            and (instance is None or isinstance(instance, str) and SESSION_ID_PATTERN.fullmatch(instance))
            and isinstance(at, str)
        ):
            turns.append(InterruptedTurn(turn_seq, reason, instance, at))
    return tuple(turns)


def with_interrupted_turn(turns: tuple[InterruptedTurn, ...], turn: InterruptedTurn) -> tuple[InterruptedTurn, ...]:
    if any(existing.turn_seq == turn.turn_seq for existing in turns):
        return turns
    return (turn, *turns)[:INTERRUPTED_TURNS_LIMIT]


class InterruptedTurnPayload(TypedDict):
    turn_seq: int
    reason: InterruptionReason
    server_instance: str | None
    at: str


def interrupted_turns_payload(turns: tuple[InterruptedTurn, ...]) -> list[InterruptedTurnPayload]:
    return [
        InterruptedTurnPayload(turn_seq=t.turn_seq, reason=t.reason, server_instance=t.server_instance, at=t.at) for t in turns
    ]


def optional_model_override_record(payload: dict[str, Any]) -> str | None:
    value = payload.get("model_override_record")
    return value if isinstance(value, str) else None


def parse_resume_info(payload: dict[str, Any]) -> ResumeInfo | None:
    status = payload.get("status")
    launch_kind = payload.get("launch_kind")
    startup_profile = payload.get("startup_profile")
    if (
        not isinstance(payload.get("engine"), str)
        or not isinstance(payload.get("cwd"), str)
        or payload.get("model") is not None
        and not isinstance(payload.get("model"), str)
        or payload.get("effort") is not None
        and not isinstance(payload.get("effort"), str)
        or payload.get("model_type") is not None
        and not isinstance(payload.get("model_type"), str)
        or launch_kind not in {"delegate", "explore", "shell", "write"}
        or startup_profile not in (None, "lightweight", "default", "full")
        or not isinstance(payload.get("turn_seq"), int)
        or isinstance(payload.get("turn_seq"), bool)
        or status not in STATUSES
    ):
        return None
    return ResumeInfo(
        engine=payload["engine"],
        cwd=payload["cwd"],
        model=payload["model"],
        effort=payload["effort"],
        model_type=payload["model_type"],
        model_override_record=optional_model_override_record(payload),
        launch_kind=launch_kind,
        startup_profile=startup_profile,
        turn_seq=payload["turn_seq"],
        status=status,
        launch_info=LaunchInfo.from_record(payload),
        result_contract_recovery_consumed=payload.get("result_contract_recovery_consumed") is True,
        started_at=payload.get("started_at") if isinstance(payload.get("started_at"), str) else None,
        session_updated_at=payload.get("session_updated_at") if isinstance(payload.get("session_updated_at"), str) else None,
        turn_id=payload.get("turn_id") if isinstance(payload.get("turn_id"), str) and payload.get("turn_id") else None,
        fast_mode=payload.get("fast_mode")
        if payload["engine"] == "codex" and isinstance(payload.get("fast_mode"), bool)
        else None,
        codex_model_provider=payload.get("codex_model_provider")
        if payload["engine"] == "codex" and isinstance(payload.get("codex_model_provider"), str)
        else None,
        codex_subscription_provider=payload.get("codex_subscription_provider")
        if payload["engine"] == "codex" and isinstance(payload.get("codex_subscription_provider"), str)
        else None,
        codex_state_provider=payload.get("codex_state_provider")
        if payload["engine"] == "codex" and isinstance(payload.get("codex_state_provider"), str)
        else None,
        claude_api_env_file=payload.get("claude_api_env_file")
        if payload["engine"] == "claude" and isinstance(payload.get("claude_api_env_file"), str)
        else None,
        # `api`は課金方式を区別する前の保存値で、Claudeバックエンドが再開時に`credits`か`payg`へ読み替える。
        gemini_connection=payload.get("gemini_connection") if payload.get("gemini_connection") in ("credits", "payg") else None,
        claude_connection=payload.get("claude_connection")
        if payload.get("claude_connection") in {"api", "credits", "payg", "subscription", "inherit"}
        else "api"
        if payload.get("claude_api_env_file")
        else None,
        confirmed_connection=payload.get("confirmed_connection")
        if payload.get("confirmed_connection") in CONFIRMED_CONNECTIONS
        else None,
        claude_role=payload.get("claude_role")
        if payload.get("claude_role") in {"orchestrator", "delegate"}
        else "orchestrator"
        if payload.get("model_type") == "cli"
        else "delegate",
    )


def validate_session_id(session_id: str) -> None:
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
        raise ValueError(f"invalid session_id: {session_id}")

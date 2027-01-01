from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import pathlib
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, Literal, NotRequired, Protocol, Required, TypedDict

from agent_toolkit._atk import candidate_exclusions, launch_admission_port
from agent_toolkit._atk.loop.neglect import History as NeglectHistory
from agent_toolkit._atk.loop.neglect import Observation as NeglectObservation
from agent_toolkit._atk.loop_state import place_status, state_file
from agent_toolkit._common import claude_quota_guard, quota_failure, stop_reasons
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, redact_diagnostic_values

LANE_REASON_HEADING = "## この場所の段取り"


_RELEASE_RETRY_SECONDS = 60.0


ERROR_EXCERPT_CHARS = 600
ACTIVE_STATUSES = frozenset({"pending", "starting", "running"})


@dataclasses.dataclass(frozen=True)
class Launch:
    state: Literal["pending", "full", "started", "failed"]
    session_id: str | None = None
    conversation_id: str | None = None
    detail: str = ""
    failure: Mapping[str, Any] | None = None
    policies: str | None = None


@dataclasses.dataclass(frozen=True)
class SessionInfo:
    status: str | None
    tokens: float | None = None
    window: float | None = None
    quota: quota_failure.Failure | None = None
    started_at: str | None = None
    result_held: bool = False
    engine: str | None = None
    connection: str | None = None
    authentication_failed: bool = False
    error: str = ""
    result_waiting: bool = False


def quota(value: Mapping[str, Any]) -> quota_failure.Failure | None:
    engine = value.get("engine") if isinstance(value.get("engine"), str) else None
    failure = quota_failure.from_public(value.get("quota_failure"))
    if failure is None:
        failure = quota_failure.classify(value.get("error"), engine=engine)
    if failure is None and value.get("status") == "running":
        failure = _usage_wait(value.get("api_error"), engine)
    if failure is not None and failure.engine is None and engine is not None:
        failure = dataclasses.replace(failure, engine=engine)
    return failure


def error_excerpt(value: Mapping[str, Any]) -> str:
    error = redact_diagnostic_values(value.get("error"))
    if not error:
        return ""
    if isinstance(error, Mapping):
        rest = {key: item for key, item in error.items() if key not in ("message", "diagnostics") and item}
        parts = [str(error.get("message") or ""), json.dumps(rest, ensure_ascii=False) if rest else ""]
        text = " ".join(filter(None, parts))
    else:
        text = str(error)
    return diagnostic_excerpt(text, prefix_chars=ERROR_EXCERPT_CHARS, collapse_whitespace=True).strip()


def authentication_failed(value: Mapping[str, Any]) -> bool:
    return quota_failure.is_authentication(value.get("quota_failure")) or (
        value.get("status") == "failed" and quota_failure.authentication(value.get("error"))
    )


def _usage_wait(error: object, engine: str | None) -> quota_failure.Failure | None:
    if not isinstance(error, Mapping) or error.get("type") != quota_failure.USAGE_LIMIT:
        return None
    limit_type, resets_at = error.get("limit_type"), error.get("resets_at")
    return quota_failure.Failure(
        quota_failure.USAGE_LIMIT,
        waits=True,
        limit_type=limit_type if isinstance(limit_type, str) else None,
        resets_at=resets_at if isinstance(resets_at, str) else None,
        engine=engine,
    )


@dataclasses.dataclass(frozen=True)
class LaunchExclusion:
    engine: str
    model: str | None
    effort: str | None
    reason: str
    resets_at: object
    quota: bool


def launch_exclusions(launch: Launch) -> Iterable[LaunchExclusion]:
    for item in (launch.failure or {}).get("excluded") or ():
        if not isinstance(item, Mapping):
            continue
        engine = item.get("engine")
        if isinstance(engine, str):
            reason = str(item.get("reason") or "")
            model, effort = (value if isinstance(value := item.get(key), str) else None for key in ("model", "effort"))
            limited = candidate_exclusions.quota_exclusion(engine, reason)
            yield LaunchExclusion(engine, model, effort, reason, item.get("resets_at"), limited)


def launch_failure_reason(launch: Launch, excluded: Iterable[str] = ()) -> str:
    skipped = set(excluded)
    other: dict[str, str] = {}
    for item in launch_exclusions(launch):
        if item.engine not in skipped and not item.quota:
            other.setdefault(item.engine, item.reason.splitlines()[0] if item.reason else "理由なし")
    return "; ".join(f"{engine}: {reason}" for engine, reason in sorted(other.items())) or launch.state


def launch_failure_auth(launch: Launch, excluded: Iterable[str] = ()) -> dict[str, Any]:
    skipped = set(excluded)
    auth_engines: set[str] = set()
    other_found = False
    for item in launch_exclusions(launch):
        if item.engine in skipped or item.quota:
            continue
        if quota_failure.authentication_reason(item.reason):
            auth_engines.add(item.engine)
        else:
            other_found = True
    if not auth_engines:
        return {"kind": "none", "engines": []}
    return {"kind": "mixed" if other_found else "all", "engines": sorted(auth_engines)}


def stops_failure_auth(state: State) -> dict[str, Any]:
    if not state.failures or not state.auth_stops:
        return {"kind": "none", "engines": []}
    engines = sorted({str(engine) for _, engine in state.auth_stops if engine})
    kind = "all" if len(state.auth_stops) >= len(state.failures) else "mixed"
    return {"kind": kind, "engines": engines}


def launch_quota(launch: Launch, excluded: Iterable[str]) -> tuple[bool, set[str]]:
    failure = launch.failure
    if failure is None or launch.state != "failed":
        return False, set()
    skipped = set(excluded)
    items = tuple(launch_exclusions(launch))
    engines = {item.engine for item in items}
    limited = {item.engine for item in items if item.quota} - skipped
    kind = failure.get("kind")
    if kind == "no_candidates":
        return bool(engines) and engines - skipped <= limited, limited
    if kind == "unavailable":
        return bool(limited) and all(item.quota or item.engine in skipped for item in items), limited
    if kind == "quota_exhausted":
        return True, engines - skipped
    return False, set()


def launch_releases(launch: Launch, engines: Iterable[str], now: float, wait: float) -> dict[str, float]:
    times: dict[str, list[float]] = {engine: [] for engine in engines}
    for item in launch_exclusions(launch):
        if not item.quota or item.engine not in times:
            continue
        try:
            at = datetime.datetime.fromisoformat(str(item.resets_at)).timestamp()
        except ValueError:
            at = now + wait
        if at <= now or item.reason.startswith(claude_quota_guard.REASON_PREFIX):
            at = min(max(at, now + _RELEASE_RETRY_SECONDS), now + wait)
        times[item.engine].append(at)
    return {engine: min(values, default=now + wait) for engine, values in times.items()}


def claude_launch_limit(launch: Launch) -> str | None:
    reasons = {item.reason for item in launch_exclusions(launch) if item.engine == "claude" and item.quota}
    status, _, kind = reasons.pop().partition(":") if len(reasons) == 1 else ("", "", "")
    return kind if status == "429" and kind not in ("", "rate_limit") else None


class Delivery(enum.StrEnum):
    WAITING = "reserved"
    ACCEPTED = "accepted"
    NOT_DELIVERED = "not_delivered"
    UNCONFIRMED = "unconfirmed"
    GONE = "gone"


class Expiring(TypedDict):
    lane: str
    title: str
    agent: str
    engine: str
    resets_at: float
    text: str


@dataclasses.dataclass(frozen=True)
class CommandResult:
    handoff: bool
    text: str = ""
    urgent: bool = False
    neglect: NeglectObservation | None = None
    queue_counts: dict[str, int | None] | None = None
    subject: str | None = None
    expiring: list[Expiring] | None = None
    deferred: bool = False


@dataclasses.dataclass(frozen=True)
class Remains:
    workers: int | None
    working: tuple[str, ...] = ()
    judgments: tuple[str, ...] = ()


class CommandState(enum.Enum):
    RUNNING = enum.auto()
    LOST = enum.auto()


class WakeAttempt(TypedDict):
    session: str
    text: str | None
    items: list[str]
    at: float
    periodic: dict[str, float | None]
    cutoff: float | None
    token_notice: bool
    idle_since: float | None
    policies: NotRequired[str]


class _StartArguments(TypedDict):
    cwd: str
    label: str
    claude_quota_override: NotRequired[str]
    payg_only_engines: NotRequired[list[str]]


class OrchestratorArguments(_StartArguments):
    step: Literal["orchestrate"]
    prompt: str
    excluded_engines: NotRequired[list[str]]


class AuditArguments(_StartArguments):
    role: str
    params: dict[str, str]


class QueueArguments(_StartArguments):
    mode: Literal["delegate"]
    model_type: Literal["chores_fast"]
    prompt: str


type LaunchArguments = OrchestratorArguments | AuditArguments | QueueArguments


class Operations(Protocol):
    def start(self, key: str, arguments: LaunchArguments, replaces: str | None = None) -> Launch: ...

    def stop(self, session_id: str) -> None: ...
    def discard_ended(self, session_id: str) -> None: ...
    def info(self, session_id: str) -> SessionInfo: ...
    def deliver(self, session_id: str, delivery_id: str, text: str | None) -> Delivery: ...

    def journal(self) -> Iterable[Mapping[str, Any]]: ...
    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str: ...
    def close_failure(self, proposal: str, name: str | None) -> bool: ...
    def apply_budget(
        self, budget: Mapping[str, Any], before_apply: Callable[[], None]
    ) -> Literal["applied", "declined", "outdated"] | None: ...
    def registered_lanes(self) -> set[str] | None:
        pass

    def audit_remotes(self) -> list[place_status.RemoteState]: ...

    def quota_pressed(self, now: float) -> bool: ...

    def claude_recovered(self, limit_type: str | None, since: float) -> bool: ...

    def refresh_codex(self) -> None: ...

    def admissions(self, now: float) -> Sequence[launch_admission_port.Admission]: ...

    def connection_stops(self, now: float) -> list[stop_reasons.ConnectionStop]: ...

    def record_connection(self, stop: stop_reasons.ConnectionStop) -> None: ...

    def clear_connections(self, engine: str | None, connections: Iterable[str], now: float) -> None: ...

    def vacancy(self) -> AbstractContextManager[bool]: ...

    def forget_declined_starts(self) -> None: ...

    def publishing_place(self) -> bool: ...

    def start_command(self, ident: str, key: str, since: float) -> None: ...

    def command_result(self, ident: str) -> CommandResult | CommandState: ...
    def stop_command(self, ident: str) -> None: ...
    def launch_status(self, key: str) -> Launch: ...

    def withdraw(self, key: str, reason: str) -> bool: ...

    def retire(self, key: str) -> None: ...

    def drain_remains(self) -> Remains: ...
    def disable_service(self) -> str | None: ...


Outcome = Literal["continue", "stop"]

UNDELIVERED_LIMIT = 2
WAKE_TIMEOUT_SECONDS = 900
FAILURE_WINDOW_SECONDS = 3600
FAILURE_PAUSE_SECONDS = 1800
"""スーパーバイザーを終えてsystemdに起動し直させると、残った失敗の記録で直後に再び止まり、10秒ごとの試行を繰り返すため、
自身で休む。 pyfltr: allow-comment(判断の理由)
"""
FAILURE_NOTICE_SECONDS = 1800
"""監査役の起動照会かオーケストレーターへの送信が同じ理由でこの時間失敗し続けたら、1回通知する。

伝言を受け取らない会話の交代（`WAKE_TIMEOUT_SECONDS`）と起動の待ち（`LAUNCH_TIMEOUT_SECONDS`）で解けない失敗だけを通知する長さにする。
pyfltr: allow-comment(判断の理由)
"""
VACANCY_SECONDS = 10.0
"""1回ごとに全会話の状態を数えるため、点検のたびには確かめない。 pyfltr: allow-comment(判断の理由)"""
LAUNCH_TIMEOUT_SECONDS = 600
DELIVERY_DEADLINE_SECONDS = 540
"""届けるべき項目の最古がこの時間を超えたら、急がない項目だけでも、モデルのターンの途中でも送る。

到着から10分以内に届けるため、取り込みと点検の間隔（各30秒）の分だけ10分より短くする。
監査役は600秒を超えた滞留を起こしの途絶と判定する（`process-loop-audit`の役割文書）。
10分は、変更前の24時間の知らせを再生し、起こす費用の減りが小さくなる長さから選んだ
（`docs/development/design-process-loop.md`「起こし方」）。 pyfltr: allow-comment(判断の理由)
"""
HANDOFF_RETRY_SECONDS = 600
HANDOFF_REQUEST = "request"
HANDOFF_DISTRIBUTION = "distribution"
HANDOFF_USAGE = "usage"
HANDOFF_STALL_SECONDS = 600


def deliverable(item: Mapping[str, Any]) -> bool:
    return not item.get("quiet")


AUDIT_INTERVAL_SECONDS = 3600
AUDIT_TIMEOUT_SECONDS = 3600
AUDIT_ROLE = "process-loop-audit"
FINISHING_REASON = "稼働中のprocess-loopを続ける起動"
AUDIT_LABEL = "監査役"
AUDIT_DIRECTORY = "audit"
AUDIT_LAST = "last.md"
AUDIT_HISTORY = "history"
AUDIT_LINE_FINDINGS = (
    "監査役（スーパーバイザーが1時間ごとに起動する独立したセッション）の伝言。"
    "各項目を処置するか、処置しない理由をターンの出力に残す（次の監査役が確かめる）。"
)
AUDIT_LINE_QUIET = "監査役（スーパーバイザーが1時間ごとに起動する独立したセッション）の結果。伝言は無い。"
"""process-loop画面は`伝言は無い。`の有無で、監査の伝言の有無を見分ける（`static/process_loop.js`）。
pyfltr: allow-comment(連動先)
"""
AUDIT_URGENT = "【重要】"
AUDIT_NOTHING = "オーケストレーターへの伝言: なし"
AUDIT_REQUESTS_SAVED = (
    "別の場所への依頼の伝言（スーパーバイザーの記録。配達はatk wi process-loop tell --status <ID>で確かめる）:"
)


class PendingItem(TypedDict, total=False):
    id: Required[str]
    queued_at: float
    unconfirmed: list[str]
    lost: int
    session: str | None
    agent_name: str
    status: str | None
    notice: bool
    body: str | None
    next_action: str
    diagnostic: dict[str, Any]
    notices: str
    improvement_ids: list[str]
    unsaved_improvements: int
    uwi_answered: str
    choice_only: bool
    held: bool
    prev_host: str
    prev_session: str
    target_repo: str
    text: str
    note: str
    said_at: float
    until: str | None
    replaces: str | None
    release: str
    keep: bool
    superseded: bool
    revokes: list[str]
    audit: str
    quiet: bool
    periodic: str
    urgent: bool
    queue_counts: dict[str, int | None]
    previous: dict[str, int | None] | None
    last_throughput: dict[str, int] | None
    drain: Literal["start", "resumed", "remains"]
    remains: list[str]
    vacancy: bool
    intake_ready: int
    expiring: list[Expiring]
    awi: str
    commented: bool
    policies: dict[str, list[str]]


class DrainState(TypedDict):
    at: float
    checked_at: float | None
    workers: int | None
    working: list[str]
    judgments: list[str]
    own: list[str]
    idle_since: float | None
    reminded_at: float | None


class FailureStreak(TypedDict):
    reason: str
    since: float
    notified: bool
    last: NotRequired[float]
    logged: NotRequired[bool]
    distribution_checked: NotRequired[bool]
    proposal: NotRequired[str]
    title: NotRequired[str]
    context: NotRequired[dict[str, Any]]
    update: NotRequired[dict[str, str]]
    uwi: NotRequired[str]


@dataclasses.dataclass
class State:
    supervisor_id: str
    orchestrator: str | None = None
    generation: int = 0
    launch_attempt: int = 0
    launch_since: float | None = None
    legacy_launches: list[str] = dataclasses.field(default_factory=list)
    distribution: str = ""
    ingested: int = 0
    pending: list[PendingItem] = dataclasses.field(default_factory=list)
    last_wake_at: float = 0.0
    cutoff_delivered: float | None = None
    last_decision_at: float | None = None
    last_periodic_at: float | None = None
    delivered_queue: dict[str, dict[str, int | None]] = dataclasses.field(default_factory=dict)
    last_throughput: dict[str, int] | None = None
    token_notice: bool = False
    orchestrators: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    pending_handoff: dict[str, str] | None = None
    handoff_suspended: dict[str, str] | None = None
    handoff_retry_at: float | None = None
    failures: list[float] = dataclasses.field(default_factory=list)
    failure_pause_until: float | None = None
    service_scope: str | None = None
    distribution_seen: str | None = None
    distribution_first_at: float | None = None
    distribution_changed_at: float | None = None
    budget_wait: dict[str, Any] | None = None
    usage_wait_seen: list[Any] | None = None
    exhaustion: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    launch_payg: dict[str, Any] | None = None
    orchestrator_payg: list[str] = dataclasses.field(default_factory=list)
    payg_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    limit_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    auth_stops: list[list[Any]] = dataclasses.field(default_factory=list)
    distribution_update_attempted: list[str] = dataclasses.field(default_factory=list)
    distribution_update_status: dict[str, Any] | None = None
    failure_pause_cause: str | None = None
    quota_seen: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    launch_wait_engines: list[str] | None = None
    periodic_runs: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    periodic_handed: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    intake_ready: list[str] = dataclasses.field(default_factory=list)
    expiring_told: dict[str, float] = dataclasses.field(default_factory=dict)
    neglect: NeglectHistory | None = None
    periodic_sent: dict[str, float] = dataclasses.field(default_factory=dict)
    periodic_origin: float | None = None
    orchestrators_pruned_until: float | None = None
    messages_done: list[str] = dataclasses.field(default_factory=list)
    awis_seen: str | None = None
    user_policies: dict[str, list[Any]] | None = None
    deferred_uwi_posts: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    recovered_failures: dict[str, str | None] = dataclasses.field(default_factory=dict)
    failure_streaks: dict[str, FailureStreak] = dataclasses.field(default_factory=dict)
    outages: int = 0
    undelivered: int = 0
    undelivered_at: float | None = None
    journal_restarts: int = 0
    audit_session: str | None = None
    audit_places: dict[str, str] = dataclasses.field(default_factory=dict)
    audit_deferred_to: str | None = None
    audit_retry_at: float = 0
    audit_running_hosts: list[str] = dataclasses.field(default_factory=list)
    audit_rechecking: list[str] = dataclasses.field(default_factory=list)
    audit_attempt: int = 0
    audit_started_at: float | None = None
    audit_succeeded_at: float | None = None
    audit_failure_count: int = 0
    audit_last_failure_at: float | None = None
    audit_last_failure_reason: str | None = None
    audit_launching: bool = False
    audit_refused_full: bool = False
    audit_ended: bool = False
    wake_attempts: dict[str, WakeAttempt] = dataclasses.field(default_factory=dict)
    wake_sequence: int = 0
    drain: DrainState | None = None

    def held_wake_items(self) -> set[str]:
        return {item for attempt in self.wake_attempts.values() for item in attempt["items"]}


def load(directory: pathlib.Path) -> State:
    try:
        raw = state_file.read_strict(directory)
        broken = raw is not None and not isinstance(raw.get("supervisor_id"), str)
    except ValueError:
        raw, broken = None, True
    if broken:
        kept = directory / f"state.broken-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.json"
        (directory / state_file.NAME).replace(kept)
        print(
            f"ERROR process-loop: スーパーバイザーの状態の内容が壊れているため、{kept}へ残して作り直した",
            file=sys.stderr,
            flush=True,
        )
    if raw is None or broken:
        return State(supervisor_id=str(uuid.uuid4()))
    fields = {field.name for field in dataclasses.fields(State)}
    state = State(**{key: value for key, value in raw.items() if key in fields})
    state.legacy_launches += [*raw.get("abandoned", ()), *raw.get("audit_abandoned", ())]
    if "cutoff_delivered" not in raw and state.last_wake_at:
        state.cutoff_delivered = state.last_wake_at
    if notice := raw.get("rotation_notice"):
        note = notice.get("note") or "（無し）"
        text = f"前任 {notice['predecessor']} から交代した（理由: {notice['reason']}）。引き継ぎ: {note}"
        if delivered := notice.get("delivered"):
            text += f"。前任の最後のターンへ届けた伝言: {delivered}"
        state.pending.insert(0, {"id": f"rotation-{state.generation}", "note": text})
    revoked = {
        ident for item in state.pending for ident in (*item.get("revokes", ()), item.get("release"), item.get("replaces"))
    }
    state.pending += [_former_kept(row) for row in raw.get("kept") or () if row["id"] not in revoked]
    for attempt in state.wake_attempts.values():
        # 前のバージョンは、マージ待ちの知らせを含む伝言だけに本文を残した。 pyfltr: allow-comment(判断の理由)
        attempt.setdefault("text", None)
        attempt.setdefault("idle_since", None)
    return state


def _former_kept(row: Mapping[str, Any]) -> PendingItem:
    """前のバージョンが契約に残した続けて守る指示は、外す操作がなくなるため、一度だけ届けて先行適用へ移させる。
    pyfltr: allow-comment(判断の理由)
    """
    item: PendingItem = {"id": f"kept-{row['id']}", "text": str(row["text"]), "keep": True}
    if row.get("said_at") is not None:
        item["said_at"] = row["said_at"]
    if row.get("until"):
        item["until"] = row["until"]
    return item


def record_exhaustion(state: State, now: float, causes: list[str]) -> None:
    history = state.exhaustion
    if causes == (history[-1]["causes"] if history else []):
        return
    history.append({"at": now, "causes": causes})
    while len(history) > 1 and history[1]["at"] <= now - 7 * 86400:
        history.pop(0)

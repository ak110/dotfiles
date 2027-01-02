from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import logging
import time
from collections.abc import Mapping
from typing import Literal

from agent_toolkit._agents_server import (
    api_credits,
    backends,
    codex_weekly_reserve,
    configured_model,
    managed_interrupt,
    manager_start_lifecycle,
    resume_waits,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import CALLER_EXCLUDED_REASON
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate
from agent_toolkit._atk import (
    antigravity_usage,
    candidate_exclusions,
    claude_connection,
    codex_connection,
    payg_launch,
)
from agent_toolkit._atk import claude_usage_refresh as _claude_usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import launch_refresh as _launch_refresh
from agent_toolkit._atk.loop import supervisor_payg
from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    connection_limit,
    delegated_session,
    runtime_environment,
    stop_reasons,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

type Entry = Literal["preview", "start", "direct", "reply"]

CLAUDE_PACE_NEXT_ACTION = (
    "使用率が前回のリセットからの経過の割合を超え、Claudeの従量課金の週予算もないため、"
    "process-loopの新しい作業のClaudeでの起動を後回しにした。工程の次の候補（Codex・agy）があればそちらで起動する。"
    "レーンの担当などがオーケストレーターの下で起動する担当は仕上げとして扱うため、この理由では止まらない。"
    "オーケストレーターが着手済みの作業を仕上げる起動なら、ユーザーに尋ねずに"
    "`atk agents start`へ`--claude-quota-override <理由>`を渡して"
    "再実行する（この指定があれば、ホストの負荷が高い間も断られない）。新しい作業は経過の割合が使用率に並ぶまで待つか、"
    "急ぎの不良なら`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従って次回リセットまで保護を外す。"
)


CODEX_REFRESH_SECONDS = 60.0


@dataclasses.dataclass(frozen=True)
class Admission:
    candidate: ModelCandidate
    blocked: backends.StartCandidateUnavailable | None
    review_at: datetime.datetime | None = None
    cause: Literal["pace", "reached"] | None = None
    payment: _config_resolution.PaygMode | Literal["recorded"] = "all"

    @property
    def reason(self) -> str | None:
        return None if self.blocked is None else self.blocked.reason

    @property
    def retry_at(self) -> datetime.datetime | None:
        if self.blocked is None:
            return None
        return self.blocked.retain_until or self.review_at


def new_work(caller: str | None, *, finishing: bool, env: Mapping[str, str] | None = None) -> bool:
    environment = runtime_environment.environment() if env is None else env
    return not finishing and managed_interrupt.launched_by_supervisor(
        caller, rerun_caller=environment.get(delegated_session.RERUN_CALLER)
    )


def _claude_role(model_type: str) -> str:
    return "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"


def _fetch_claude_quota(role: str) -> None:
    if (limit := connection_limit.current()) is not None and limit.engine == "claude" and limit.waits_on_exhaustion():
        selected = claude_connection.configured_connection("subscription")
    else:
        selected = next(
            item
            for item in claude_connection.candidates(role, payg_mode="exclude").connections
            if item.kind in {"subscription", "inherit"}
        )
    _claude_usage_refresh.refresh_claude(selected, None)


def _refresh_claude_quota(role: str) -> bool:
    return _launch_refresh.refresh_for_launch("claude", lambda: _fetch_claude_quota(role))


def claude_usage_recovered(limit_type: str | None, since: float, model_type: str) -> bool:
    verdict = resume_waits.usage_recovery(limit_type, since)
    if verdict.recovered:
        return True
    if verdict.check_at is not None and time.time() < verdict.check_at:
        return False
    return _refresh_claude_quota(_claude_role(model_type)) and resume_waits.usage_recovery(limit_type, since).recovered


def refresh_codex() -> bool:
    async def refresh() -> bool:
        async with asyncio.timeout(CODEX_REFRESH_SECONDS):
            return await codex_weekly_reserve.refresh()

    return asyncio.run(refresh())


def _claude_subscription_applies(model_type: str, *, try_credits: bool) -> bool:
    if _config_resolution.PAYG_MODE.get() == "only":
        return False
    role = _claude_role(model_type)
    limit = connection_limit.current()
    if limit is not None and limit.kind != "subscription":
        return False
    if (limit is None or limit.prepaid) and claude_connection.managed():
        available = claude_connection.candidates(role).connections
        if available and available[0].kind == "credits":
            if not try_credits:
                return not api_credits.claude_confirmed(available[0].api_env_file)
            available = api_credits.order(
                available, lambda connection: connection.kind, engine="claude", guard_credit_file=available[0].api_env_file
            )
        if not available or available[0].kind != "subscription":
            return False
    return True


def _timestamp(value: object) -> datetime.datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return datetime.datetime.fromtimestamp(value, datetime.UTC)


def _claude_block(candidate: ModelCandidate, model_type: str, *, new_work: bool, refresh: bool, record: bool) -> Admission:
    block = configured_model.claude_quota_block(
        new_work=new_work,
        model_type=model_type,
        refresh=(lambda: _refresh_claude_quota(_claude_role(model_type))) if refresh else None,
    )
    if block is None:
        return Admission(candidate, None)
    window, prediction, decision = block
    now = datetime.datetime.now(datetime.UTC)
    released_at = claude_quota_guard.released_at(window, now=now.timestamp()) if decision.reason == "pace" else None
    review_at = _timestamp(released_at if decision.reason == "pace" else window.get("resets_at"))
    if record:
        claude_quota_guard.record_quota_block(now.timestamp(), released_at)
    if not record:
        released_at = None
    blocked = backends.StartCandidateUnavailable(
        claude_quota_guard.format_block_reason(window, prediction, decision),
        next_action=(
            "上限に達しているため、別エンジン候補かリセット後へ回す。"
            if decision.reason == "reached"
            else CLAUDE_PACE_NEXT_ACTION
        ),
        scope="launch_engine",
        retain_until=_timestamp(released_at),
    )
    return Admission(candidate, blocked, review_at=review_at, cause="reached" if decision.reason == "reached" else "pace")


def check_antigravity_quota(model: str | None, effort: str | None) -> None:
    if any(
        kind != "subscription" and _config_resolution.agy_offers(kind, model, effort)
        for kind in _config_resolution.agy_payments(model)
    ):
        return
    now = datetime.datetime.now(datetime.UTC)
    resets_at = antigravity_usage.antigravity_exhausted_until(model, now=now.timestamp())
    if resets_at is None:
        return
    until = datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    raise backends.StartCandidateUnavailable(antigravity_cli.describe_quota("観測残量0%", until), retain_until=until)


def judge(
    candidate: ModelCandidate,
    model_type: str,
    *,
    new_work: bool,
    entry: Entry = "preview",
    env: Mapping[str, str] | None = None,
    refresh: bool = False,
    record: bool = False,
    subscription: bool = True,
) -> Admission:
    engine = candidate[0]
    if entry == "reply":
        reason = codex_weekly_reserve.reply_block(subscription=subscription) if engine == "codex" else None
        return Admission(candidate, None if reason is None else backends.StartCandidateUnavailable(reason))
    try:
        if engine == "claude":
            if entry == "direct":
                if env is not None and claude_connection.has_api_auth(env):
                    return Admission(candidate, None)
            elif not _claude_subscription_applies(model_type, try_credits=entry == "start" or not new_work):
                return Admission(candidate, None)
            return _claude_block(candidate, model_type, new_work=new_work, refresh=refresh, record=record)
        if engine == "codex":
            if entry == "direct" and env is not None and codex_connection.api_key_login(env):
                return Admission(candidate, None)
            blocked = codex_weekly_reserve.start_block(model_type, direct=entry == "direct")
            review_at = None if blocked is None else _timestamp(codex_weekly_reserve.block_reset())
            return Admission(candidate, blocked, review_at=review_at)
        if engine == "agy":
            check_antigravity_quota(candidate[1], candidate[2])
    except backends.StartCandidateUnavailable as error:
        return Admission(candidate, error)
    return Admission(candidate, None)


def check_claude_quota(
    model_type: str, *, new_work: bool, entry: Entry = "start", env: Mapping[str, str] | None = None
) -> None:
    blocked = judge(("claude", "", ""), model_type, new_work=new_work, entry=entry, env=env, refresh=True, record=True).blocked
    if blocked is not None:
        raise blocked


async def check(
    candidate: ModelCandidate,
    model_type: str,
    *,
    new_work: bool,
    entry: Entry = "start",
    env: Mapping[str, str] | None = None,
) -> None:
    if candidate[0] == "claude":
        await run_file_operation(check_claude_quota, model_type, new_work=new_work, entry=entry, env=env)
        return
    if candidate[0] == "codex" and not (entry == "direct" and env is not None and codex_connection.api_key_login(env)):
        await codex_weekly_reserve.check_start(model_type, direct=entry == "direct")
        return
    admission = await run_file_operation(
        judge,
        candidate,
        model_type,
        new_work=new_work,
        entry=entry,
        env=env,
        refresh=True,
        record=True,
    )
    if admission.blocked is not None:
        raise admission.blocked


def claude_subscription_block(model_type: str, *, new_work: bool) -> backends.StartCandidateUnavailable | None:
    return _claude_block(("claude", "", ""), model_type, new_work=new_work, refresh=False, record=False).blocked


async def check_reply(*, subscription: bool) -> None:
    if not subscription:
        return
    await codex_weekly_reserve.refresh_stale(reserve_only=True)
    admission = await run_file_operation(
        judge, ("codex", "", ""), "delegate", new_work=False, entry="reply", subscription=subscription
    )
    if admission.blocked is not None:
        raise ActionableError(
            Check.AUTHORITY.explain(admission.blocked.reason + "。新しいターンを開始していない（実行中のターンは止めない）"),
            next_action=codex_weekly_reserve.NEXT_ACTION,
        )


@_config_resolution.budget_preview()
def claude_new_work_block(model_type: str = "execute") -> Admission | None:
    admission = judge(("claude", "", ""), model_type, new_work=True)
    return None if admission.blocked is None else admission


type Passes = list[tuple[_config_resolution.PaygMode | Literal["recorded"], list[ModelCandidate]]]


def payg_pass_candidates(candidates: list[ModelCandidate], model_type: str) -> list[ModelCandidate]:
    engines = {engine for engine in {candidate[0] for candidate in candidates} if payg_launch.available(engine, model_type)}
    return [
        candidate
        for candidate in candidates
        if candidate[0] in engines or candidate[0] == "agy" and _config_resolution.agy_payg_ready(candidate[1])
    ]


def trial_passes(
    model_type: str,
    candidates: list[ModelCandidate],
    excluded: dict[ModelCandidate, str],
    recorded: Mapping[ModelCandidate, str],
    *,
    explicit: bool,
    last_candidate: ModelCandidate | None = None,
) -> Passes:
    passes: Passes
    if connection_limit.current() is not None or model_type == "cli":
        passes = [("all", candidates)]
    else:
        payg_candidates = payg_pass_candidates(candidates, model_type)
        payg_only = {candidate for candidate in candidates if candidate[0] in manager_start_lifecycle.PAYG_ONLY_ENGINES.get()}
        for candidate in payg_only:
            excluded[candidate] = CALLER_EXCLUDED_REASON
        regular = [candidate for candidate in candidates if candidate not in payg_only]
        passes = list(
            _config_resolution.payment_passes(
                model_type,
                [candidate for candidate in regular if candidate not in excluded],
                payg_candidates,
                not explicit,
            )
        )
        retry = [candidate for candidate in regular if candidate in recorded]
        if retry:
            index = len(passes) - int(bool(passes and passes[-1][0] == "only"))
            passes.insert(index, ("recorded", retry))
    if last_candidate in candidates:
        others: Passes = [(mode, [candidate for candidate in batch if candidate != last_candidate]) for mode, batch in passes]
        fallback: Passes = [(mode, [candidate for candidate in batch if candidate == last_candidate]) for mode, batch in passes]
        passes = others + fallback
    return [(mode, batch) for mode, batch in passes if batch]


def quota_recorded(excluded: Mapping[ModelCandidate, str], candidates: list[ModelCandidate]) -> dict[ModelCandidate, str]:
    return {
        candidate: excluded[candidate]
        for candidate in candidates
        if candidate in excluded and candidate_exclusions.quota_exclusion(candidate[0], excluded[candidate])
    }


def _recovered(stop: stop_reasons.ConnectionStop, now: float) -> bool:
    """枠の空きだけで回復とみなすと、観測に出ない拒否の間、取り直すたびに断られる起動を繰り返すため、30分は空ける。
    pyfltr: allow-comment(判断の理由)
    """
    if stop.waits or stop.connection != stop_reasons.SUBSCRIPTION or not stop.usage_limited:
        return False
    try:
        return candidate_exclusions.observed_recovery(
            stop.engine, stop.model, stop.recorded_at, now, unseen_limit_seconds=stop_reasons.RETENTION_SECONDS
        ).recovered
    except OSError, ValueError:
        return False


def connection_stops(model_type: str, now: float) -> list[stop_reasons.ConnectionStop]:
    return [stop for stop in stop_reasons.connection_stops(model_type, now=now) if not _recovered(stop, now)]


def _connection_refusal(
    candidate: ModelCandidate,
    model_type: str,
    payment: _config_resolution.PaygMode | Literal["recorded"],
    stops: list[stop_reasons.ConnectionStop],
) -> Admission | None:
    connection = stop_reasons.PAYG if payment == "only" else stop_reasons.SUBSCRIPTION
    held = [stop for stop in stops if stop.stops(candidate, connection)]
    if held:
        stop = max(held, key=lambda item: item.until)
        until = _timestamp(stop.until)
        blocked = backends.StartCandidateUnavailable(stop.describe(), retain_until=until)
        return Admission(candidate, blocked, review_at=until, payment=payment)
    if payment == "only" and model_type == "orchestrate" and not supervisor_payg.available(candidate[0], model_type):
        blocked = backends.StartCandidateUnavailable("従量課金の週予算の残りに、1回分の見込み額が収まらない")
        return Admission(candidate, blocked, payment=payment)
    return None


def _stage_candidates(model_type: str, launch_kind: LaunchKind) -> list[ModelCandidate]:
    candidates = atk_config.parse_unresolved_model_candidates(model_type, launch_kind=launch_kind)
    if limit := connection_limit.current():
        return [candidate for candidate in candidates if candidate[0] == limit.engine]
    return candidates


@_config_resolution.budget_preview()
def evaluate(
    model_type: str, *, launch_kind: LaunchKind = "delegate", new_work: bool | None = None, now: float | None = None
) -> list[Admission]:
    """オーケストレーターの起動は仕上げとして扱われるため、指定がなければ新しい作業とみなさない。
    pyfltr: allow-comment(判断の理由)
    """
    if new_work is None:
        new_work = model_type != "orchestrate"
    held = connection_stops(model_type, time.time() if now is None else now)
    candidates = _stage_candidates(model_type, launch_kind)
    excluded = manager_start_lifecycle.effective_recorded_exclusions(model_type, launch_kind, candidates, ignore_rejected=False)
    stops = candidate_exclusions.current_stops(model_type, launch_kind, now=datetime.datetime.now(datetime.UTC))
    recorded = quota_recorded(excluded, candidates)
    passes = trial_passes(model_type, candidates, excluded, recorded, explicit=False)
    regular_skipped = set(excluded) - set(recorded)
    metered_skipped: set[ModelCandidate] = set()
    admitted: dict[ModelCandidate, Admission] = {}
    refused: dict[ModelCandidate, Admission] = {}
    for payment, batch in passes:
        skipped = metered_skipped if payment == "only" else regular_skipped
        mode: _config_resolution.PaygMode = "exclude" if payment == "recorded" else payment
        for candidate in batch:
            if candidate in skipped or candidate in admitted:
                continue
            if (stopped := _connection_refusal(candidate, model_type, payment, held)) is not None:
                refused.setdefault(candidate, stopped)
                continue
            with _config_resolution.payg_mode_scope(mode):
                result = judge(candidate, model_type, new_work=new_work)
            result = dataclasses.replace(result, payment=payment)
            if result.blocked is None:
                admitted[candidate] = result
                continue
            refused.setdefault(candidate, result)
            if result.blocked.scope == "launch_engine" and not candidate_exclusions.quota_exclusion(
                candidate[0], result.blocked.reason
            ):
                skipped.update(item for item in candidates if item[0] == candidate[0])
            else:
                skipped.add(candidate)
    for candidate in candidates:
        if candidate not in admitted and candidate not in refused:
            stop = stops.get(candidate) if candidate in excluded else None
            reason = excluded.get(candidate, "起動の順に含まれない")
            until = None if stop is None else stop.until
            refused[candidate] = Admission(candidate, backends.StartCandidateUnavailable(reason, retain_until=until))
    order = [*admitted.values(), *(item for candidate, item in refused.items() if candidate not in admitted)]
    return order


def next_candidate(admissions: list[Admission]) -> Admission | None:
    return next((item for item in admissions if item.blocked is None), None)


def _refresh_codex_for_assignment(model_type: str) -> None:
    with _config_resolution.payg_mode_scope("exclude"), contextlib.suppress(backends.StartCandidateUnavailable):
        asyncio.run(codex_weekly_reserve.refresh_for_start(model_type))


@_config_resolution.budget_preview()
def assignment_block() -> Admission | None:
    """割り当てでは、起動時に再試行できるだけのクレジットを使える枠に数えない。
    動いているレーンへ足したWIは、レーン担当が仕上げとして起動するため、起動の時には止まらない。
    誰も起動しない間も解除に気付けるよう、古い観測は取り直す。 pyfltr: allow-comment(判断の理由)
    """
    engines = {candidate[0] for candidate in _stage_candidates("execute", "delegate")}
    if not engines:
        blocked = backends.StartCandidateUnavailable("この会話の接続の制限に合う候補が`execute`にない")
        return Admission(("", "", ""), blocked)
    if "claude" in engines:
        judge(("claude", "", ""), "execute", new_work=True, refresh=True)
    admissions = evaluate("execute")
    if "codex" in engines and all(item.blocked or item.candidate[0] != "claude" for item in admissions):
        _refresh_codex_for_assignment("execute")
        admissions = evaluate("execute")
    return admissions[0] if next_candidate(admissions) is None else None

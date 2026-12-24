"""委譲先の候補を起動できるかを、候補ごとに1つの判定で決める。  pyfltr: allow-comment

起動（`start`）・直接起動（`claude -p`・`codex exec`）・追送の入口と、画面とコマンドの表示が、同じ`judge`の結果を使う。
入口ごとの違い（直接起動の認証、追送は取り置きだけを見ること）は引数で渡す。
観測を取り直すのは起動と追送の時だけで、表示は手元の観測だけで判定する。
"""

from __future__ import annotations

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
from agent_toolkit._atk import antigravity_usage, candidate_exclusions, claude_connection, codex_connection, payg_launch
from agent_toolkit._atk import claude_usage_refresh as _claude_usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import launch_refresh as _launch_refresh
from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    connection_limit,
    delegated_session,
    runtime_environment,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

type Entry = Literal["start", "direct", "reply"]
"""起動の入口。`start`は`start`、`direct`は`claude -p`・`codex exec`の直接起動、`reply`は追送。  pyfltr: allow-comment"""

CLAUDE_PACE_NEXT_ACTION = (
    "使用率が前回のリセットからの経過の割合を超え、Claudeの従量課金の週予算もないため、"
    "process-loopの新しい作業のClaudeでの起動を後回しにした。工程の次の候補（Codex・agy）があればそちらで起動する。"
    "レーンの担当などがオーケストレーターの下で起動する担当は仕上げとして扱うため、この理由では止まらない。"
    "オーケストレーターが着手済みの作業を仕上げる起動なら、ユーザーに尋ねずに"
    '`start`へ`claude_quota_override="<理由>"`を渡して再実行する（この指定があれば、ホストの負荷が高い間も断られない）。新しい作業は経過の割合が使用率に並ぶまで待つか、'
    "急ぎの不良なら`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従って次回リセットまで保護を外す。"
)


RECOVERY_FRESH_SECONDS = resume_waits.RECOVERY_CHECK_SECONDS / 2
"""回復の点検で、観測を取り直さずに使う長さ。  pyfltr: allow-comment

点検の間隔と同じにすると、前の点検で取った観測をまだ新しいとみなし、1回おきにしか取り直さない。
"""


@dataclasses.dataclass(frozen=True)
class Admission:
    """候補1つの起動の可否。`blocked`がNoneなら起動できる。  pyfltr: allow-comment"""

    candidate: ModelCandidate
    blocked: backends.StartCandidateUnavailable | None
    agy_subscription_exhausted: bool = False
    """agyのサブスクリプションが尽き、特典の経路で起動する。  pyfltr: allow-comment"""
    review_at: datetime.datetime | None = None
    """観測から分かる見直しの時刻（解除見込み・リセット）。除外の期限として保存はしない。  pyfltr: allow-comment"""
    cause: Literal["pace", "reached"] | None = None
    """Claudeの週次枠で止めた時の区分。  pyfltr: allow-comment"""
    payment: _config_resolution.PaygMode | Literal["recorded"] = "all"
    """起動が試す支払いの巡（`trial_passes`）。`only`は従量課金の巡。  pyfltr: allow-comment"""

    @property
    def reason(self) -> str | None:
        return None if self.blocked is None else self.blocked.reason

    @property
    def retry_at(self) -> datetime.datetime | None:
        if self.blocked is None:
            return None
        return self.blocked.retain_until or self.review_at


def new_work(caller: str | None, *, finishing: bool, env: Mapping[str, str] | None = None) -> bool:
    """起動がprocess-loopの新しい作業か。  pyfltr: allow-comment

    オーケストレーターが始める、仕上げでない起動だけを新しい作業とする。

    レーンの担当などがオーケストレーターの下で起動するレビュー・調査・検証は、申告がなくても仕上げとして扱う。
    `finishing`は後任の起動か`claude_quota_override`を渡した起動である。
    """
    environment = runtime_environment.environment() if env is None else env
    return not finishing and managed_interrupt.launched_by_supervisor(
        caller, rerun_caller=environment.get(delegated_session.RERUN_CALLER)
    )


def _claude_role(model_type: str) -> str:
    return "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"


def _fetch_claude_quota(role: str) -> None:
    if connection_limit.current() == ("claude", "subscription"):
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
    """`since`から待っているClaudeの枠が、解除予定より前に回復したかを返す。  pyfltr: allow-comment

    待つ会話だけになると利用枠の通知が届かないため、古い観測は取り直してから判定する。
    """
    if resume_waits.usage_recovered(limit_type, since):
        return True
    observed_at = resume_waits.usage_observed_at(limit_type)
    if observed_at is not None and time.time() - observed_at <= RECOVERY_FRESH_SECONDS:
        return False
    return _refresh_claude_quota(_claude_role(model_type)) and resume_waits.usage_recovered(limit_type, since)


def _claude_subscription_applies(model_type: str) -> bool:
    if _config_resolution.PAYG_MODE.get() == "only":
        return False
    role = _claude_role(model_type)
    limit = connection_limit.current()
    if limit is not None and limit.kind != "subscription":
        return False
    if limit is None and claude_connection.managed():
        available = claude_connection.candidates(role).connections
        if role == "delegate" and available and available[0].kind == "credits":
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
    """週次枠で止めるか。見直しの時刻は、ペース超過なら解除見込み、上限到達ならリセットとする。  pyfltr: allow-comment"""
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
    # 除外の期限（retain_until）は起動の記録だけに使う。表示は保存せずに見直しの時刻（review_at）を出す。  pyfltr: allow-comment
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


def check_antigravity_quota(model: str | None, recorded: str | None = None) -> bool:
    """サブスクリプションで起動する候補の枯渇を観測と除外の記録（`recorded`）で判定する。  pyfltr: allow-comment

    尽きていれば、特典の経路で起動できる候補はTrueを返し、他の候補は観測の解除の時刻まで外す。
    記録だけの枯渇は候補の解決が外す（`recorded_exclusions`）ため、ここでは外さない。
    """
    if _config_resolution.agy_payment(model) != "subscription":
        return False
    now = datetime.datetime.now(datetime.UTC)
    resets_at = antigravity_usage.antigravity_exhausted_until(model, now=now.timestamp())
    credits = _config_resolution.agy_credits_ready(model)
    if resets_at is None:
        return credits and recorded is not None and candidate_exclusions.quota_exclusion("agy", recorded)
    if credits:
        return True
    until = datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    raise backends.StartCandidateUnavailable(antigravity_cli.describe_quota("観測残量0%", until), retain_until=until)


def judge(
    candidate: ModelCandidate,
    model_type: str,
    *,
    launch_kind: LaunchKind = "delegate",
    new_work: bool,
    entry: Entry = "start",
    env: Mapping[str, str] | None = None,
    refresh: bool = False,
    record: bool = False,
    subscription: bool = True,
) -> Admission:
    """候補を今起動できるかを決める。起動の入口と表示が使う唯一の判定。  pyfltr: allow-comment

    `refresh`はClaudeの古い観測を取り直す（起動の時だけ）。Codexの観測の取り直しは`check`が先に済ませる。
    `record`はClaudeの保護で止めた記録を残す（起動の時だけ）。
    `env`は直接起動の呼出元の環境で、APIキーの認証ならサブスクリプションの保護を通さない。
    追送（`entry="reply"`）は実行中の会話の続きで、Codexのサブスクリプション（`subscription`）の取り置きだけを見る。
    """
    engine = candidate[0]
    if entry == "reply":
        reason = codex_weekly_reserve.reply_block(subscription=subscription) if engine == "codex" else None
        return Admission(candidate, None if reason is None else backends.StartCandidateUnavailable(reason))
    try:
        if engine == "claude":
            if entry == "direct":
                if env is not None and claude_connection.has_api_auth(env):
                    return Admission(candidate, None)
            elif not _claude_subscription_applies(model_type):
                return Admission(candidate, None)
            return _claude_block(candidate, model_type, new_work=new_work, refresh=refresh, record=record)
        if engine == "codex":
            if entry == "direct" and env is not None and codex_connection.api_key_login(env):
                return Admission(candidate, None)
            blocked = codex_weekly_reserve.start_block(model_type, direct=entry == "direct")
            review_at = None if blocked is None else _timestamp(codex_weekly_reserve.block_reset())
            return Admission(candidate, blocked, review_at=review_at)
        if engine == "agy":
            now = datetime.datetime.now(datetime.UTC)
            recorded = candidate_exclusions.current_reasons(model_type, launch_kind, now=now).get(candidate)
            return Admission(candidate, None, agy_subscription_exhausted=check_antigravity_quota(candidate[1], recorded))
    except backends.StartCandidateUnavailable as error:
        return Admission(candidate, error)
    return Admission(candidate, None)


def check_claude_quota(
    model_type: str, *, new_work: bool, entry: Entry = "start", env: Mapping[str, str] | None = None
) -> None:
    """Claudeの起動の直前の判定。  pyfltr: allow-comment

    古い観測を取り直し、止めるなら記録して`StartCandidateUnavailable`を送出する。
    """
    blocked = judge(("claude", "", ""), model_type, new_work=new_work, entry=entry, env=env, refresh=True, record=True).blocked
    if blocked is not None:
        raise blocked


async def check(
    candidate: ModelCandidate,
    model_type: str,
    *,
    launch_kind: LaunchKind = "delegate",
    new_work: bool,
    entry: Entry = "start",
    env: Mapping[str, str] | None = None,
) -> bool:
    """起動の直前に古い観測を取り直して`judge`で判定し、止めるなら`StartCandidateUnavailable`を送出する。  pyfltr: allow-comment

    返り値はagyのサブスクリプションが尽きて特典の経路で起動するか。
    """
    if candidate[0] == "claude":
        await run_file_operation(check_claude_quota, model_type, new_work=new_work, entry=entry, env=env)
        return False
    if candidate[0] == "codex" and not (entry == "direct" and env is not None and codex_connection.api_key_login(env)):
        await codex_weekly_reserve.check_start(model_type, direct=entry == "direct")
        return False
    admission = await run_file_operation(
        judge,
        candidate,
        model_type,
        launch_kind=launch_kind,
        new_work=new_work,
        entry=entry,
        env=env,
        refresh=True,
        record=True,
    )
    if admission.blocked is not None:
        raise admission.blocked
    return admission.agy_subscription_exhausted


def claude_subscription_block(model_type: str, *, new_work: bool) -> backends.StartCandidateUnavailable | None:
    """Claudeのサブスクリプションへ切り替える前の判定。接続の順は呼出元が決め、観測は取り直さない。  pyfltr: allow-comment

    API接続で動く会話がサブスクリプションへ戻る時（`resume_waits`）に使う。
    """
    return _claude_block(("claude", "", ""), model_type, new_work=new_work, refresh=False, record=False).blocked


async def check_reply(*, subscription: bool) -> None:
    """追送の直前の判定。古い取り置きの観測を取り直して`judge`（`entry="reply"`）で判定する。  pyfltr: allow-comment

    止めるなら`ActionableError`を送出する。実行中のturnは止めない。
    """
    if not subscription:
        return
    await codex_weekly_reserve.refresh_stale(reserve_only=True)
    admission = await run_file_operation(
        judge, ("codex", "", ""), "delegate", new_work=False, entry="reply", subscription=subscription
    )
    if admission.blocked is not None:
        raise ActionableError(
            Check.AUTHORITY.explain(admission.blocked.reason + "。新しいturnを開始していない（実行中のturnは止めない）"),
            next_action=codex_weekly_reserve.NEXT_ACTION,
        )


@_config_resolution.budget_preview()
def claude_new_work_block(model_type: str = "execute") -> Admission | None:
    """表示用。process-loopの新しい作業をClaudeで始める時に、利用枠の保護が止める判定。  pyfltr: allow-comment

    観測は取り直さない。
    """
    admission = judge(("claude", "", ""), model_type, new_work=True)
    return None if admission.blocked is None else admission


type Passes = list[tuple[_config_resolution.PaygMode | Literal["recorded"], list[ModelCandidate]]]


def payg_pass_candidates(candidates: list[ModelCandidate], model_type: str) -> list[ModelCandidate]:
    """従量課金の巡で試す候補。従量課金で今起動できるエンジンの候補に限る。  pyfltr: allow-comment"""
    engines = {engine for engine in {candidate[0] for candidate in candidates} if payg_launch.available(engine, model_type)}
    return [candidate for candidate in candidates if candidate[0] in engines]


def trial_passes(
    model_type: str,
    candidates: list[ModelCandidate],
    excluded: dict[ModelCandidate, str],
    recorded: Mapping[ModelCandidate, str],
    *,
    explicit: bool,
    last_candidate: ModelCandidate | None = None,
) -> Passes:
    """起動が候補を試す順を、支払いの巡ごとに返す。起動（`start`）と表示（`evaluate`）が同じ順を使う。  pyfltr: allow-comment

    接続限定と`cli`は1巡で試す。それ以外は、サブスクリプションの巡と従量課金の巡（`payment_passes`）に分け、
    利用枠の記録で外した候補（`recorded`）は、従量課金だけの最後の巡の前に再試行の巡として試す。
    サブスクリプションで拒否済みのengine（`PAYG_ONLY_ENGINES`）は`excluded`へ加え、従量課金の巡だけで試す。
    `last_candidate`は前任が使った候補で、各巡の最後へ回す。
    """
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
    """除外のうち、利用枠の記録だけで外した候補。起動は再試行の巡で試し直す。  pyfltr: allow-comment"""
    return {
        candidate: excluded[candidate]
        for candidate in candidates
        if candidate in excluded and candidate_exclusions.quota_exclusion(candidate[0], excluded[candidate])
    }


@_config_resolution.budget_preview()
def evaluate(model_type: str, *, launch_kind: LaunchKind = "delegate") -> list[Admission]:
    """表示用。新しい作業を`launch_kind`で始める時の候補ごとの可否を、起動が試す順に返す。  pyfltr: allow-comment

    最初の起動できる候補が、起動が使う候補である。どの巡でも起動できない候補は、最初に外れた理由で返す。
    除外の記録・全滅時の記録の解除・利用枠の記録の再試行・支払いの順・接続限定は、起動と同じ
    `effective_recorded_exclusions`・`trial_passes`で決める。
    モデル一覧による候補の解決と、起動の後の失敗（429など）は、起動してみないと分からないため含めない。
    """
    candidates = atk_config.parse_unresolved_model_candidates(model_type, launch_kind=launch_kind)
    if limit := connection_limit.current():
        candidates = [candidate for candidate in candidates if candidate[0] == limit.engine]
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
        if payment == "all":
            skipped.update(recorded)
        mode: _config_resolution.PaygMode = "exclude" if payment == "recorded" else payment
        for candidate in batch:
            if candidate in skipped or candidate in admitted:
                continue
            choice = None if connection_limit.current() is not None else (model_type, candidate)
            with _config_resolution.payg_mode_scope(mode, choice):
                result = judge(candidate, model_type, launch_kind=launch_kind, new_work=True)
            result = dataclasses.replace(result, payment=payment)
            if result.blocked is None:
                admitted[candidate] = result
                continue
            refused.setdefault(candidate, result)
            # 起動と同じく、エンジン単位の拒否は同じ巡の同じエンジンを、利用枠の不足は候補だけを外す。  pyfltr: allow-comment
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
    """`evaluate`の結果のうち、新しい作業の起動が使う候補。どれも起動できなければNone。  pyfltr: allow-comment"""
    return next((item for item in admissions if item.blocked is None), None)

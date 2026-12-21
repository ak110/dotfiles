"""委譲先の候補を起動できるかを、候補ごとに1つの判定で決める。  pyfltr: allow-comment

起動（`start`）・直接起動（`claude -p`・`codex exec`）・追送の入口と、画面とコマンドの表示が、同じ`judge`の結果を使う。
入口ごとの違い（直接起動の認証、追送は取り置きだけを見ること）は引数で渡す。
観測を取り直すのは起動と追送の時だけで、表示は手元の観測だけで判定する。
"""

from __future__ import annotations

import dataclasses
import datetime
import logging
from collections.abc import Mapping
from typing import Literal

from agent_toolkit._agents_server import (
    api_credits,
    backends,
    codex_weekly_reserve,
    configured_model,
    managed_interrupt,
    manager_start_lifecycle,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate
from agent_toolkit._atk import antigravity_usage, candidate_exclusions, claude_connection, codex_connection
from agent_toolkit._atk import claude_usage_refresh as _claude_usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import launch_refresh as _launch_refresh
from agent_toolkit._common import antigravity_cli, claude_quota_guard, connection_limit, unavailable_candidates

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

type Entry = Literal["start", "direct"]
"""起動の入口。`start`はagents_serverの`start`、`direct`は`claude -p`・`codex exec`の直接起動。  pyfltr: allow-comment"""

CLAUDE_PACE_NEXT_ACTION = (
    "使用率が前回のリセットからの経過の割合を超え、Claudeの従量課金の週予算もないため、"
    "process-loopの新しい作業のClaudeでの起動を後回しにした。工程の次の候補（Codex・agy）があればそちらで起動する。"
    "レーンの担当などがオーケストレーターの下で起動する担当は仕上げとして扱うため、この理由では止まらない。"
    "オーケストレーターが着手済みの作業を仕上げる起動なら、ユーザーに尋ねずに"
    '`start`へ`claude_quota_override="<理由>"`を渡して再実行する。新しい作業は経過の割合が使用率に並ぶまで待つか、'
    "急ぎの不良なら`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従って次回リセットまで保護を外す。"
)


@dataclasses.dataclass(frozen=True)
class Admission:
    """候補1つの起動の可否。`blocked`がNoneなら起動できる。  pyfltr: allow-comment"""

    candidate: ModelCandidate
    blocked: backends.StartCandidateUnavailable | None
    agy_subscription_exhausted: bool = False
    """agyのサブスクリプションが尽き、特典の経路で起動する。  pyfltr: allow-comment"""

    @property
    def reason(self) -> str | None:
        return None if self.blocked is None else self.blocked.reason

    @property
    def retry_at(self) -> datetime.datetime | None:
        return None if self.blocked is None else self.blocked.retain_until


def new_work(caller: str | None, *, finishing: bool) -> bool:
    """起動がprocess-loopの新しい作業か。  pyfltr: allow-comment

    オーケストレーターが始める、仕上げでない起動だけを新しい作業とする。

    レーンの担当などがオーケストレーターの下で起動するレビュー・調査・検証は、申告がなくても仕上げとして扱う。
    `finishing`は後任の起動か`claude_quota_override`を渡した起動である。
    """
    return not finishing and managed_interrupt.launched_by_supervisor(caller)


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


def _claude_block(model_type: str, *, new_work: bool, refresh: bool, record: bool) -> backends.StartCandidateUnavailable | None:
    block = configured_model.claude_quota_block(
        new_work=new_work,
        model_type=model_type,
        refresh=(lambda: _refresh_claude_quota(_claude_role(model_type))) if refresh else None,
    )
    if block is None:
        return None
    window, prediction, decision = block
    now = datetime.datetime.now(datetime.UTC)
    # 解除の見込みは起動の記録と除外の期限に使う。表示は解除見込みを自分の時刻で求める。  pyfltr: allow-comment
    released_at = claude_quota_guard.released_at(window, now=now.timestamp()) if record and decision.reason == "pace" else None
    if record:
        try:
            claude_quota_guard.record_quota_block(now.timestamp(), released_at)
        except OSError, ValueError:
            _LOG.warning("claude_quota_block_record_failed", exc_info=True)
    return backends.StartCandidateUnavailable(
        claude_quota_guard.format_block_reason(window, prediction, decision),
        next_action=(
            "上限に達しているため、別エンジン候補かリセット後へ回す。"
            if decision.reason == "reached"
            else CLAUDE_PACE_NEXT_ACTION
        ),
        scope="launch_engine",
        retain_until=None if released_at is None else datetime.datetime.fromtimestamp(released_at, datetime.UTC),
    )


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
) -> Admission:
    """候補を今起動できるかを決める。起動の入口と表示が使う唯一の判定。  pyfltr: allow-comment

    `refresh`はClaudeの古い観測を取り直す（起動の時だけ）。Codexの観測の取り直しは`check`が先に済ませる。
    `record`はClaudeの保護で止めた記録を残す（起動の時だけ）。
    `env`は直接起動の呼出元の環境で、APIキーの認証ならサブスクリプションの保護を通さない。
    """
    engine = candidate[0]
    try:
        if engine == "claude":
            if entry == "direct":
                if env is not None and claude_connection.has_api_auth(env):
                    return Admission(candidate, None)
            elif not _claude_subscription_applies(model_type):
                return Admission(candidate, None)
            return Admission(candidate, _claude_block(model_type, new_work=new_work, refresh=refresh, record=record))
        if engine == "codex":
            if entry == "direct" and env is not None and codex_connection.api_key_login(env):
                return Admission(candidate, None)
            return Admission(candidate, codex_weekly_reserve.start_block(model_type, direct=entry == "direct"))
        if engine == "agy":
            recorded = unavailable_candidates.load_unavailable_candidates(
                model_type, launch_kind, now=datetime.datetime.now(datetime.UTC)
            ).get(candidate)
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


def claude_new_work_block(model_type: str = "execute") -> backends.StartCandidateUnavailable | None:
    """表示用。process-loopの新しい作業をClaudeで始める時に、利用枠の保護が止める理由。  pyfltr: allow-comment

    観測は取り直さない。
    """
    return judge(("claude", "", ""), model_type, new_work=True).blocked


def evaluate(model_type: str, *, launch_kind: LaunchKind = "delegate") -> list[Admission]:
    """表示用。工程の候補ごとに、新しい作業を`launch_kind`で始める時の可否を返す。観測は取り直さない。  pyfltr: allow-comment

    起動が候補を外す除外の記録（`unavailable_candidates`）も、起動と同じく外れる理由に含める。
    """
    candidates = atk_config.parse_unresolved_model_candidates(model_type, launch_kind=launch_kind)
    recorded = manager_start_lifecycle.recorded_exclusions(model_type, launch_kind, candidates, ignore_rejected=False)
    results: list[Admission] = []
    for candidate in candidates:
        if (reason := recorded.get(candidate)) is not None:
            results.append(Admission(candidate, backends.StartCandidateUnavailable(reason)))
            continue
        results.append(judge(candidate, model_type, launch_kind=launch_kind, new_work=True))
    return results

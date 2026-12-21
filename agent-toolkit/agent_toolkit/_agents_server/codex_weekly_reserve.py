from __future__ import annotations

from agent_toolkit._agents_server import codex_providers, codex_spawn_diagnostics
from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import codex_connection, config_resolution, launch_refresh, usage_refresh
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_models, codex_reserve, connection_limit, usage_settings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import usage_control

NEXT_ACTION = (
    "Codexの委譲は週の利用枠のリセット後に再開する。急ぎの作業はClaudeなど別エンジンの候補で起動する。"
    "ユーザーのChatGPT・Codexの利用には影響しない。"
)

LIMIT_NEXT_ACTION = (
    "Codexの委譲は利用枠のリセット後に再開する。リセット予定より早く回復することもあるため、起動のたびに観測を読み直す。"
    "急ぎの作業はClaudeなど別エンジンの候補で起動する。"
)


async def _fetch() -> None:
    await codex_models.with_app_server(usage_refresh.read_codex_usage, on_spawn=codex_spawn_diagnostics.observe("weekly_usage"))


async def refresh() -> bool:
    """起動・継続の判定の前に観測を取り直す。  pyfltr: allow-comment

    失敗の扱いと合流は`launch_refresh.refresh_for_launch_async`に従う。
    """
    return await launch_refresh.refresh_for_launch_async("codex", _fetch)


def _observed() -> tuple[bool, codex_reserve.Reserve | None]:
    margin = config_resolution.codex_reserve_margin()
    if margin is None:
        return False, None
    return True, codex_reserve.observed(margin_percent=margin)


def _recoverable(limit: codex_reserve.Limit) -> bool:
    """`codex_auto_reset`のリセット権で回復しうるかを返す。在庫が未観測なら回復しうるとする。  pyfltr: allow-comment

    期間配分の判断が今のアカウントの権利の温存を選んでいれば、起動しても使わないため回復しないとする。
    """
    if not limit.weekly_only or not config_resolution.codex_auto_reset_enabled():
        return False
    current = config_resolution.current_account("codex")
    if current is not None and usage_control.reset_held(current.removeprefix("codex:"), limit.resets_at):
        return False
    count = usage_settings.read_metadata("codex").get("reset_available_count")
    return not isinstance(count, (int, float)) or isinstance(count, bool) or count > 0


def blocking_limit() -> codex_reserve.Limit | None:
    """手元の観測だけで、起動を止める上限到達を返す。観測は取り直さない。  pyfltr: allow-comment

    起動前の検査（`start_block`）と、従量課金へ移る前に他の候補を数える判定（`configured_model`）が同じ条件を使う。
    """
    limit = codex_reserve.limit_reached()
    if limit is None or codex_reserve.stale(limit) or should_wait("codex", limit.limit_type) or _recoverable(limit):
        return None
    return limit


def subscription_first(role: str) -> bool:
    if not codex_connection.managed():
        return True
    entries = codex_connection.provider_entries(role, payg_mode="exclude")
    return bool(entries) and entries[0][0] == "subscription"


def _check_providers(role: str) -> bool:
    if not codex_connection.managed():
        return True
    entries = codex_connection.provider_entries(role)
    if not entries:
        raise StartCandidateUnavailable(codex_providers.unavailable_message([]), scope="launch_engine")
    return entries[0][0] == "subscription"


def _subscription_applies(model_type: str | None, *, direct: bool) -> bool:
    """この起動がサブスクリプションの利用枠を使うか。  pyfltr: allow-comment

    接続先が1つもなければ`StartCandidateUnavailable`を送出する。
    """
    if direct:
        _check_providers(codex_connection.role_of(model_type))
        return True
    limit = connection_limit.current()
    if limit is None:
        if not _check_providers(codex_connection.role_of(model_type)):
            return False
    elif limit != ("codex", "subscription"):
        return False
    return config_resolution.PAYG_MODE.get() != "only"


def _subscription_block() -> StartCandidateUnavailable | None:
    _, reserve = _observed()
    if reserve is not None and reserve.reached:
        return StartCandidateUnavailable(reserve.describe(), next_action=NEXT_ACTION, scope="launch_engine")
    limit = blocking_limit()
    if limit is not None:
        return StartCandidateUnavailable(limit.describe(), next_action=LIMIT_NEXT_ACTION, scope="launch_engine")
    return None


def start_block(model_type: str | None, *, direct: bool = False) -> StartCandidateUnavailable | None:
    """手元の観測だけで、Codexの候補の起動を止める理由を返す。止めなければNone。観測は取り直さない。  pyfltr: allow-comment

    `direct`は`codex exec`を直接起動する入口で、委譲用の接続順・接続限定によるスキップを通さない。
    起動の入口（`check_start`）は古い観測を取り直してからこの判定を使い、表示はこの判定をそのまま使う。
    """
    try:
        applies = _subscription_applies(model_type, direct=direct)
    except StartCandidateUnavailable as error:
        return error
    return _subscription_block() if applies else None


def reply_block(*, subscription: bool) -> str | None:
    """追送を止める理由。追送は取り置きだけを見る（実行中のturnは止めない）。  pyfltr: allow-comment"""
    if not subscription:
        return None
    _, reserve = _observed()
    return reserve.describe() if reserve is not None and reserve.reached else None


async def _refresh_stale(*, reserve_only: bool = False) -> None:
    """起動・追送の判定の前に、古い観測だけを取り直す。上限未満の古い上限の観測は取り直さない。  pyfltr: allow-comment

    取り置きの観測は古ければ取り直す。上限到達の観測は古ければ取り直す（リセット予定より早い不定期のリセットを起動の前に反映するため）。
    上限未満の古い観測は取り直さない（起動の失敗が観測を更新し、次の起動で判定できるため）。
    """
    enabled, reserve = await run_file_operation(_observed)
    if enabled and codex_reserve.stale(reserve):
        await refresh()
    if reserve_only:
        return
    limit = await run_file_operation(codex_reserve.limit_reached)
    if limit is not None and codex_reserve.stale(limit):
        await refresh()


async def check_start(model_type: str | None, *, direct: bool = False) -> None:
    if not await run_file_operation(_subscription_applies, model_type, direct=direct):
        return
    await _refresh_stale()
    blocked = await run_file_operation(_subscription_block)
    if blocked is not None:
        raise blocked


async def check_reply(*, subscription: bool) -> None:
    if not subscription:
        return
    await _refresh_stale(reserve_only=True)
    reason = await run_file_operation(reply_block, subscription=subscription)
    if reason is not None:
        raise ActionableError(
            Check.AUTHORITY.explain(reason + "。新しいturnを開始していない（実行中のturnは止めない）"),
            next_action=NEXT_ACTION,
        )

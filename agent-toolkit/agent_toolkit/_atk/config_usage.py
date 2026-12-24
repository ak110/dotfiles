from __future__ import annotations

import argparse
import getpass
import json
import math
import pathlib
import socket
import sys
import time
from collections.abc import Callable
from typing import Any

from agent_toolkit._atk import config_resolution, config_settings, help_text, launch_admission_port, payg_peers
from agent_toolkit._atk.config_usage_view import MODEL_ORDER_POLICY as MODEL_ORDER_POLICY
from agent_toolkit._atk.config_usage_view import USAGE_METADATA_FIELDS as USAGE_METADATA_FIELDS
from agent_toolkit._atk.config_usage_view import USAGE_WINDOW_FIELDS as USAGE_WINDOW_FIELDS
from agent_toolkit._atk.config_usage_view import AccountSetting as AccountSetting
from agent_toolkit._atk.config_usage_view import CodexReserve as CodexReserve
from agent_toolkit._atk.config_usage_view import DisplayAccount as DisplayAccount
from agent_toolkit._atk.config_usage_view import FailedStage as FailedStage
from agent_toolkit._atk.config_usage_view import ResetAccount as ResetAccount
from agent_toolkit._atk.config_usage_view import ResetEditor as ResetEditor
from agent_toolkit._atk.config_usage_view import ResolvedStage as ResolvedStage
from agent_toolkit._atk.config_usage_view import StageView as StageView
from agent_toolkit._atk.config_usage_view import TemporaryView as TemporaryView
from agent_toolkit._atk.config_usage_view import UsageDisplay as UsageDisplay
from agent_toolkit._atk.config_usage_view import WindowSource as WindowSource
from agent_toolkit._atk.config_usage_view import _cli_metadata as _cli_metadata
from agent_toolkit._atk.config_usage_view import _display_key as _display_key
from agent_toolkit._atk.config_usage_view import _display_window as _display_window
from agent_toolkit._atk.config_usage_view import _payg_reservation_text as _payg_reservation_text
from agent_toolkit._atk.config_usage_view import _temporary_view as _temporary_view
from agent_toolkit._atk.config_usage_view import account_display_key as account_display_key
from agent_toolkit._atk.config_usage_view import account_settings_view as account_settings_view
from agent_toolkit._atk.config_usage_view import allowed_temporary_key as allowed_temporary_key
from agent_toolkit._atk.config_usage_view import cli_windows as cli_windows
from agent_toolkit._atk.config_usage_view import display_windows as display_windows
from agent_toolkit._atk.config_usage_view import drop_missing_from_report as drop_missing_from_report
from agent_toolkit._atk.config_usage_view import fast_start_snapshot as fast_start_snapshot
from agent_toolkit._atk.config_usage_view import normalized_window as normalized_window
from agent_toolkit._atk.config_usage_view import payg_share_lines as payg_share_lines
from agent_toolkit._atk.config_usage_view import profile_windows as profile_windows
from agent_toolkit._atk.config_usage_view import report_fetch as report_fetch
from agent_toolkit._atk.config_usage_view import report_window_keys as report_window_keys
from agent_toolkit._atk.config_usage_view import reset_editor_snapshot as reset_editor_snapshot
from agent_toolkit._atk.config_usage_view import stage_model_lines as stage_model_lines
from agent_toolkit._atk.config_usage_view import stage_models_view as stage_models_view
from agent_toolkit._atk.config_usage_view import update_temporary as update_temporary
from agent_toolkit._atk.config_usage_view import usage_display_snapshot as usage_display_snapshot
from agent_toolkit._atk.config_usage_view import validate_temporary as validate_temporary
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    claude_quota_guard,
    codex_reserve,
    display_time,
    payg_budget,
    registry_index,
    session_registry,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.usage_observation import StoredWindow
from agent_toolkit._common.usage_settings import read_metadata, read_settings, temporary_settings
lazy from agent_toolkit._atk import usage_control


def build_parser(sub: Any) -> None:
    usage = help_text.add_command(
        sub,
        "usage",
        **help_text.HELP["atk config usage"],
    )
    usage.add_argument("--json", action="store_true", help="詳細をJSONで表示する")
    usage.add_argument("--refresh", action="store_true", help="両エンジンの利用枠を更新してから表示する")
    usage.add_argument(
        "--allocation",
        "--work-revision",
        "--decision-file",
        dest="removed_allocation",
        nargs="?",
        const="",
        help=argparse.SUPPRESS,
    )
    allocation = help_text.add_command(sub, "allocation", **help_text.HELP["atk config allocation"])
    allocation.add_argument(
        "action",
        type=lambda value: "snapshot" if value == "show" else value,
        choices=("snapshot", "claim", "commit"),
        help="snapshot（showでも同じ）は読むだけ、claimは判断の材料を集める、commitは判断を保存する",
    )
    allocation.add_argument(
        "--save-claim",
        action="store_true",
        help="claim用。材料（materials）と、decisionの原稿を入れた提出用（submission）のファイルを作り、パスだけを返す",
    )
    allocation.add_argument(
        "--work-revision",
        help=("claim用。締切・優先度・見込みを変えた仕事の版。前と違う値なら、次の担当の起動時に配分を見直す"),
    )
    allocation.add_argument(
        "--reset-check",
        action="store_true",
        help="claim用。役割allocation-reset-checkだけが使う。読んだことを配分の見直しとして記録しない",
    )
    allocation.add_argument(
        "--decision-file",
        type=pathlib.Path,
        help=(
            "commit用。claimが返したreadとdecisionの組のJSON。readは受け取ったまま変えず、decisionのreasonは必ず書く。"
            "使えない候補は外して保存し、理由をdroppedで返す"
        ),
    )
    temporary = help_text.add_command(
        sub,
        "temporary",
        **help_text.HELP["atk config temporary"],
    )
    actions = help_text.add_subcommands(temporary, dest="temporary_action", required=False, show_help_when_missing=True)
    set_ = help_text.add_command(
        actions,
        "set",
        **help_text.HELP["atk config temporary set"],
    )
    set_.add_argument(
        "key", help="一時指定する工程別モデル（execute_modelsなど）・週予算・Code Modeの設定キー、またはclaude_weekly_reserve"
    )
    set_.add_argument("value", help="通常設定と同じ書式の設定値")
    set_.add_argument(
        "--until", help="タイムゾーンを含む期限。claude_weekly_reserveの期限は単独で、ほかのキーは共通。省略時は明示解除まで"
    )
    clear = help_text.add_command(
        actions,
        "clear",
        **help_text.HELP["atk config temporary clear"],
    )
    clear.add_argument("key", nargs="?", help="このキーの一時指定だけを解除する。省略時は全て解除する。")
    show = help_text.add_command(
        actions,
        "show",
        aliases=["list"],
        **help_text.HELP["atk config temporary show"],
    )
    for command in (set_, clear, show):
        command.add_argument("--json", action="store_true", help="一時指定の状態をJSONで表示する")


def _scope_label(scope: str) -> str:
    if scope in ("model:opus", "model:sonnet"):
        return scope.removeprefix("model:").capitalize()
    try:
        details = json.loads(scope)
    except ValueError:
        return "対象不明"
    if not isinstance(details, dict):
        return "対象不明"
    model = details.get("model")
    surface = details.get("surface")
    model_name = (
        _clean_display_label(model.get("display_name")) or _clean_display_label(model.get("id"))
        if isinstance(model, dict)
        else ""
    )
    surface_name = _clean_display_label(surface.get("display_name") if isinstance(surface, dict) else surface)
    if surface_name:
        return f"{model_name or 'モデル不明'}（{surface_name}）"
    return model_name or "対象不明"


def _clean_display_label(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _window_display_name(window: StoredWindow) -> str:
    engine, kind, scope = _display_key(window)
    if engine == "claude" and kind == "seven_day_overage_included":
        return "週の利用枠（追加利用分を含む）"
    period = {18_000: "5時間", 604_800: "週"}.get(window["duration_seconds"], "")
    target = kind
    if engine == "codex":
        name = window.get("limit_name")
        label = {"primary": "第1枠", "secondary": "第2枠"}.get(kind.removeprefix("codex:"))
        target = name if name and name != kind else label or kind
    elif engine == "agy":
        target = window.get("limit_name") or kind
    elif kind in ("session", "weekly_all"):
        target = "全体"
    elif kind == "weekly_scoped":
        target = f"{_scope_label(scope)}（全体の週の利用枠の内数）"
    return " · ".join(filter(None, (period, target)))


def _display_weekday_time(value: float | None) -> str:
    return display_time.format_display_time(value, weekday=True)


def _claude_credit_status() -> str:
    try:
        observed_at = usage_observation.read_credit_shortage("claude")
    except OSError, ValueError:
        return "残高不足の観測を読み取れません"
    if observed_at is None:
        return "残高不足の観測なし"
    if time.time() - observed_at < usage_observation.CREDIT_SHORTAGE_TTL_SECONDS:
        status = "残高不足を期限内に観測。同じクレジット設定の会話では使用順の後ろへ回します"
    else:
        status = "観測の期限切れのため次の委譲で再び試します"
    return f"{status}。最後の観測: {_display_weekday_time(observed_at)}"


def _identity_lines(metadata: dict[str, dict[str, Any]], resolve: Callable[..., str]) -> list[str]:
    lines = [f"このホスト: {getpass.getuser()}@{socket.gethostname()}"]
    for label, engine, payg_engine in (("Claude", "claude", "claude"), ("Codex", "codex", "codex"), ("agy", "agy", "gemini")):
        profile = metadata.get(engine, {})
        account = config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))
        identifier = "不明" if account is None else account.removeprefix(f"{engine}:")[:8]
        name = resolve(payg_budget.account_setting_key(payg_engine)) or "未設定"
        lines.append(f"{label}のアカウント: 識別子={identifier}、従量課金のアカウント名={name}")
    return lines


def _quota_report(observed: usage_observation.Snapshot, raw_windows: list[StoredWindow], failures: list[str]) -> None:
    now = time.time()
    for window in display_windows(raw_windows, observed.get("history")):
        resets = window["resets_at"]
        expired = resets is not None and resets <= now
        used = None if expired else window["used_percent"]
        remaining = "不明" if used is None else f"{math.floor((100 - used) * 100 + 0.5) / 100:g}%"
        observed_at = window["observed_at"]
        sampled = window["usage_observed_at"]
        engine = {"claude": "Claude", "codex": "Codex"}.get(window["engine"], window["engine"])
        old = sampled is not None and now - sampled >= 3600
        stale = old or sampled != observed_at or any(failure.startswith(f"{engine}:") for failure in failures)
        age = "（1時間以上前）" if old else ""
        basis = f"、前回の使用率の観測={_display_weekday_time(sampled)}{age}" if used is not None and stale else ""
        observation = f"、枠の観測={_display_weekday_time(observed_at)}" if not basis or sampled != observed_at else ""
        reset_label = "前回のリセット予定" if expired else "次回リセット"
        prediction = usage_forecast.forecast(window, now=now)
        forecast_note = f"、見込み={usage_forecast.format_forecast_ja(prediction)}"
        print(
            f"{engine} · {_window_display_name(window)}: 観測残量={remaining}、{reset_label}={_display_weekday_time(resets)}"
            f"{forecast_note}{observation}{basis}"
        )


def _codex_reserve(
    metadata: dict[str, Any], *, configured: bool, auto_reset: bool, margin_percent: str, account: str | None
) -> CodexReserve:
    enabled = configured and not auto_reset
    observed = codex_reserve.observed(margin_percent=margin_percent)
    held = (
        auto_reset
        and account is not None
        and observed is not None
        and usage_control.reset_held(account.removeprefix("codex:"), observed.resets_at)
    )
    if observed is None:
        contract = str(metadata.get("contract") or "")
        plan = "" if contract.startswith("unknown") else contract
        return {
            "enabled": enabled,
            "auto_reset": auto_reset,
            "plan": plan,
            "threshold": codex_reserve.threshold(plan, margin_percent),
            "configured_threshold": codex_reserve.threshold(plan, margin_percent),
            "used_percent": None,
            "reset_held": False,
        }
    return {
        "enabled": enabled,
        "auto_reset": auto_reset,
        "plan": observed.plan,
        "threshold": observed.threshold,
        "configured_threshold": codex_reserve.threshold(observed.plan, margin_percent),
        "used_percent": observed.used_percent,
        "reset_held": held,
    }


_WAIT_TEXT = {"never": "待たない", "five-hour": "5時間枠の上限だけ待つ", "always": "すべての上限で待つ"}


def limit_policy_line(engine: str) -> str:
    policy, origin = config_resolution.limit_policy_with_origin(engine)
    reserve = "取り置かない" if policy.reserve_percent is None else f"週の利用枠の{policy.reserve_percent}%"
    source = "期間配分の判断" if origin == "decision" else "初回方針"
    if engine == "claude":
        state = read_settings()
        if temporary_settings(state).get(usage_settings.CLAUDE_RESERVE_KEY) == "off":
            reserve = "取り置かない"
            source = f"一時指定、{usage_settings.temporary_deadlines(state)[1]}まで"
        elif origin == "decision":
            source = "期間配分の判断。エージェントが決定。ユーザーの指示は一時指定で優先"
    if engine == "claude":
        guarded = config_resolution.claude_weekly_guard_enabled()
        reserve = f"取り置かない、尽きる見込みの保護={'有効' if guarded else '無効'}"
    wait = _WAIT_TEXT[policy.wait]
    if engine == "claude" and policy.wait == "always":
        wait = "週次・5時間は別接続がなければ待つ" if origin == "initial" else "週次・5時間は別接続へ移らずに待つ"
    elif policy.wait != "always" and (engine == "claude" or policy.continue_with is not None):
        after = {"connection": "別の接続", "candidate": "別の候補"}
        first = policy.continue_with or ("connection" if engine == "claude" else "candidate")
        wait += f"（待たない上限では{after.pop(first)}、{after.popitem()[1]}の順に続ける）"
    return f"{engine.capitalize()} 上限の方針: 上限での待機={wait}、手動利用の取り置き={reserve}（{source}）"


def _threshold_text(state: CodexReserve) -> str:
    text = f"{state['threshold']:g}%"
    configured = state.get("configured_threshold")
    if isinstance(configured, (int, float)) and configured != state["threshold"]:
        text += f"（週の経過で余裕幅を減らす前は{configured:g}%）"
    return text


def dispatch(
    args: argparse.Namespace,
    *,
    resolve: Callable[..., str],
    refresh: Callable[..., None] | None,
) -> None:
    if args.config_subcommand == "usage" and args.removed_allocation is not None:
        raise ActionableError(
            Check.MISTAKE.explain("期間配分の操作はatk config allocationへ移りました"),
            next_action="読み取りにはatk config allocation snapshotを使い、変更する前にatk config allocation --helpを確認する",
        )
    if args.config_subcommand == "allocation":
        if args.work_revision is not None and (args.action != "claim" or not args.work_revision.strip()):
            raise ActionableError(
                Check.MISTAKE.explain("--work-revisionには配分のclaimで仕事の版を指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        if args.save_claim and args.action != "claim":
            raise ActionableError(Check.MISTAKE.explain("--save-claimはclaim専用です"), next_action="--save-claimを外す")
        if args.reset_check and args.action != "claim":
            raise ActionableError(
                Check.MISTAKE.explain("--reset-checkは配分のclaimだけに指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        if (args.action == "commit") != (args.decision_file is not None):
            raise ActionableError(
                Check.MISTAKE.explain("commitだけに--decision-fileを指定してください"),
                next_action="atk config allocation --helpで引数を確認する",
            )
        try:
            if args.action == "commit":
                result: Any = usage_control.commit(args.decision_file)
            elif args.action == "snapshot":
                result = usage_control.read_snapshot()
            else:
                read = usage_control.save_claim if args.save_claim else usage_control.claim
                result = read(work_revision=args.work_revision, reset_check=args.reset_check)
        except (ValueError, OSError) as error:
            raise ActionableError(
                str(error),
                next_action=(
                    "示された項目を直して同じファイルを保存し直す。"
                    "直せなければatk config allocation claim --save-claimで材料を読み直す"
                ),
            ) from error
        print(json.dumps(result, ensure_ascii=False))
        return
    if args.config_subcommand == "temporary":
        change = None
        if args.temporary_action == "set":
            change = update_temporary(args.key, args.value, args.until)
        elif args.temporary_action == "clear":
            update_temporary(args.key, None, None)
        state = read_settings()
        effective = temporary_settings(state)
        temporary = _temporary_view(state)
        if args.json or not is_human_terminal(sys.stdout):
            print(json.dumps({"temporary": temporary, "effective": effective}, ensure_ascii=False))
        elif temporary["values"]:
            if change is not None:
                old_until, affected = change
                print(f"既存の一時指定の期限を変更: {old_until or '明示解除まで'} → {args.until or '明示解除まで'}")
                for key in affected:
                    print(f"  対象: {key}")
            shown = dict(temporary["values"])
            reserve = shown.pop(usage_settings.CLAUDE_RESERVE_KEY, None)
            if shown:
                print(f"一時指定の期限: {temporary['until'] or '明示解除まで'}")
            order = {key: index for index, key in enumerate(config_settings.MUTABLE_KEY_DEFAULTS)}
            for key, value in sorted(shown.items(), key=lambda item: order.get(item[0], len(order))):
                status = "適用期間内" if key in effective else "期限切れ"
                print(f"{key}: {value}（{status}）")
            if reserve is not None:
                reserve_until = temporary[usage_settings.CLAUDE_RESERVE_UNTIL]
                if usage_settings.CLAUDE_RESERVE_KEY in effective:
                    status = "適用期間内"
                elif usage_settings.expired(reserve_until):
                    status = "期限切れ"
                else:
                    status = "指定時とClaudeのアカウントが違うため適用外"
                print(f"{usage_settings.CLAUDE_RESERVE_KEY}: {reserve}（{status}。期限は単独で {reserve_until}）")
        else:
            print("一時指定はない。通常設定を使う。")
        return
    if args.refresh:
        if refresh is None:
            raise ValueError(Check.MISTAKE.explain("利用枠の更新機能が接続されていない"))
        refresh(force=True)
    observed = usage_observation.snapshot(include_history=not args.json)
    visible_windows = profile_windows(observed)
    settings = read_settings()
    metadata = {engine: read_metadata(engine) for engine in ("claude", "codex")}
    remote_hosts = config_settings.parse_remote_hosts(resolve("remote_hosts"))
    budgets = [
        payg_peers.shared_status(
            payg_budget.check_payg_budget(
                engine,
                resolve(payg_budget.budget_setting_key(engine)),
                codex_payg_provider=resolve("codex_payg_provider"),
                include_usage_when_disabled=True,
                account=payg_budget.parse_account(resolve(payg_budget.account_setting_key(engine))),
            ),
            remote_hosts,
        )
        for engine in payg_budget.ENGINES
    ]
    codex_account = config_resolution.current_account("codex")
    codex_policy = config_resolution.limit_policy("codex")
    reserve = _codex_reserve(
        metadata["codex"],
        configured=codex_policy.reserve_percent is not None,
        auto_reset=resolve("codex_auto_reset", account=codex_account) == "true",
        margin_percent=str(codex_policy.reserve_percent or 0),
        account=codex_account,
    )
    launch_admission = launch_admission_port.admissions()

    claude_guard = claude_quota_guard.status(
        enabled=config_resolution.claude_weekly_guard_enabled(),
        blocked=launch_admission.claude_new_work_block() is not None,
        include_release_estimate=not args.json,
    )
    if not args.json:
        for line in _identity_lines(metadata, resolve):
            print(line)
        for line in stage_model_lines():
            print(line)
        active = _temporary_view(settings, active_only=True)
        if active["values"] and active["values"].keys() & usage_settings.STAGE_MODEL_KEYS:
            print(
                f"このホストの工程別モデルの一時指定: {active['until'] or '明示解除まで'}（atk config temporary show で確認）"
            )
        for engine in ("claude", "codex"):
            if not any(window["engine"] == engine for window in visible_windows):
                print(f"{engine}: 利用枠は取得不明。config usage --refreshで取得する")
        failures = (
            settings.get("refresh_failures", []) if settings.get("refresh_context") == usage_settings.context_id() else []
        )
        _quota_report(observed, visible_windows, failures)
        if resolve("claude_credits_env"):
            print(f"Claude APIクレジット: {_claude_credit_status()}")
        for budget in budgets:
            label = f"{budget.engine.capitalize()} 従量課金 週次予算"
            if budget.unlimited:
                print(f"{label}: 無制限（今週の推定使用額=${budget.used_usd:.2f}）")
            elif budget.budget_usd is not None and budget.budget_usd > 0:
                remaining = budget.remaining_usd or 0.0
                print(
                    f"{label}: 上限=${budget.budget_usd:.2f}、今週の推定使用額=${budget.used_usd:.2f}、"
                    f"残額=${remaining:.2f}（日曜0:00 JST起点）{_payg_reservation_text(budget)}"
                )
            else:
                print(f"{label}: 禁止（0）")
            if budget.reason:
                print(f"  {budget.reason}")
            for line in payg_share_lines(budget):
                print(f"  {line}")
        for engine in config_resolution.INITIAL_LIMIT_POLICIES:
            print(limit_policy_line(engine))
        count = metadata["codex"].get("reset_available_count")
        count_text = f"{count:g}回" if count is not None else "未取得"
        print(f"Codex リセット権 在庫: {count_text}")
        if reserve["reset_held"]:
            print(
                "Codex リセット権の使用: 期間配分の判断で今の週の期間は温存し、上限に届いても自動では使わない"
                "（週の期間の始め直し、温存をやめる見直し、アカウントの切り替えで解ける）"
            )
        used = reserve["used_percent"]
        print(
            f"Codex 週次の取り置き: 設定={'有効' if reserve['enabled'] else '無効'}、"
            f"プラン={reserve['plan'] or '不明'}、閾値={_threshold_text(reserve)}、"
            f"使用率={'未取得' if used is None else f'{used:g}%'}"
            + (
                "（codex_auto_resetがONのため無効として扱い、利用上限に届いた時にリセット権を使う。温存中の週窓を除く）"
                if not reserve["enabled"] and reserve["auto_reset"] and codex_policy.reserve_percent is not None
                else ""
            )
        )
        forecast = claude_quota_guard.with_forecast_rate_assumption(
            claude_guard["forecast"], forecast_kind=claude_guard["forecast_kind"]
        )
        release = claude_guard.get("release_estimate")
        stop_text = "現在停止中" if claude_guard["blocked"] else "現在停止していない"
        if release:
            stop_text = f"{stop_text}。{release}"
        print(
            f"Claude 週次のペース保護: 設定={'有効' if claude_guard['enabled'] else '無効'}、見込み={forecast}"
            + (
                "（Claudeの従量課金の週予算がなく、使用率が前回のリセットからの経過の割合を超えている間、"
                f"process-loopのオーケストレーターが始める新しい作業をClaudeで始めない。{stop_text}）"
                if claude_guard["enabled"]
                else "（一時指定でペース保護を解除中）"
            )
        )
        for failure in failures:
            print(f"取得失敗: {failure}")
        if failures:
            print("取得失敗の理由を確認し、atk config usage --refreshで再取得する")
        return
    running = []
    for session_id in registry_index.pending_conversations():
        info = session_registry.resolve_conversation(session_id).resume_info
        if info is not None and info.status == "running":
            running.append(
                {
                    "session_id": session_id,
                    "engine": info.engine,
                    "model": info.model,
                    "effort": info.effort,
                    "model_type": info.model_type,
                    "fast_mode": info.fast_mode,
                }
            )
    print(
        json.dumps(
            {
                "usage": {
                    **observed,
                    "windows": cli_windows(visible_windows),
                    "current_windows": cli_windows(observed["current_windows"]),
                },
                "model_order_policy": MODEL_ORDER_POLICY,
                "allocation": usage_control.projection(),
                "stage_models": stage_models_view(),
                "temporary": _temporary_view(settings, active_only=True),
                "metadata": _cli_metadata(metadata),
                "refresh_failures": settings.get("refresh_failures", []),
                "running_sessions": running,
                "application_boundary": "稼働中のturnは終了させず、次の新規起動・継続境界で実効候補を適用",
                "payg_budget": {budget.engine: budget.to_json() for budget in budgets},
                "codex_weekly_reserve": reserve,
                "claude_weekly_quota_guard": claude_guard,
            },
            ensure_ascii=False,
        )
    )

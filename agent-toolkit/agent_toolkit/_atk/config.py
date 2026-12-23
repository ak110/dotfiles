from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections.abc import Callable
from typing import Any, cast

from agent_toolkit._atk import (
    claude_code_mode,
    config_approvals,
    config_defaults,
    config_env,
    config_repositories_cli,
    config_resolution,
    config_screen,
    config_shared_migration,
    config_stage_models,
    config_usage,
    config_verify,
    payg_remote,
)
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.config_resolution import (
    claude_weekly_guard_enabled,
    codex_auto_reset_enabled,
    codex_reserve_margin,
    connection_order,
    connections_configured,
    connections_managed,
    current_account,
    legacy_account_settings,
    limit_policy,
    payg_budget_status,
    resolve_for_current_account,
    resolve_mutable_setting,
)
from agent_toolkit._atk.config_settings import (
    CONNECTION_KINDS,
    MODEL_TYPES,
    ConfiguredRepository,
    atomic_write,
    config_environment_variable_names,
    mutable_setting_default,
    parse_remote_hosts,
    process_loop_configuration_path,
    repository_branch_settings,
    resolve_configured_repositories,
    serve_default_port,
    target_key,
)
from agent_toolkit._atk.config_settings import MUTABLE_KEY_DEFAULTS as _MUTABLE_KEY_DEFAULTS
from agent_toolkit._atk.config_settings import config_env_name as _config_env_name
from agent_toolkit._atk.config_settings import config_file_path as _config_file_path
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import (
    codex_models,
    display_time,
    env_values,
    runtime_environment,
    storage_locations,
    usage_settings,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_accounts, git_sync
lazy from agent_toolkit._atk.serve import auth_store
lazy from agent_toolkit._atk.wi import background_sync

__all__ = [
    "CONNECTION_KINDS",
    "ConfiguredRepository",
    "MODEL_TYPES",
    "_MUTABLE_KEY_DEFAULTS",
    "_config_env_name",
    "_config_file_path",
    "atomic_write",
    "claude_weekly_guard_enabled",
    "codex_auto_reset_enabled",
    "codex_reserve_margin",
    "config_environment_variable_names",
    "connection_order",
    "connections_configured",
    "connections_managed",
    "mutable_setting_default",
    "parse_remote_hosts",
    "current_account",
    "legacy_account_settings",
    "limit_policy",
    "payg_budget_status",
    "process_loop_configuration_path",
    "repository_branch_settings",
    "resolve_configured_repositories",
    "resolve_for_current_account",
    "resolve_mutable_setting",
    "serve_default_port",
    "target_key",
]


def save_mutable_settings(updates: dict[str, str]) -> bool:
    """変更可能設定の複数キーを検証して保存し、保存内容が変わったかを返す。

    他のキーと他用途の設定は保持する。値が既存の保存値と同じキーだけなら書き込まない。
    統一設定の破損と値の不正は`ValueError`（`ActionableError`を含む）、書込失敗は`OSError`で送出する。
    """
    key = _config_settings.PROCESS_LOOP_SERVICE_SETTING
    if key in updates:
        # サービスを先にそろえ、失敗したら設定を保存しない。保存に失敗したらサービスを戻す。  # pyfltr: allow-comment
        # loop.serviceはスーパーバイザーの部品を読み、その部品はこのモジュールを読む。  # pyfltr: allow-comment
        # 循環を避けるため、使うときだけ読み込む。  # pyfltr: allow-comment
        from agent_toolkit._atk.loop import service as _loop_service  # noqa: PLC0415

        _config_settings.validate_mutable_setting(key, updates[key])
        with _loop_service.saving(_config_settings.normalize_setting(key, updates[key])) as restore:
            try:
                changed = _save_mutable_settings(updates)
            except BaseException as error:
                _loop_service.undo(restore, error)
                raise
    elif updates.get(auth_store.SETTING) == "true":
        with auth_store.enabling():
            changed = _save_mutable_settings(updates)
    else:
        changed = _save_mutable_settings(updates)
    if claude_code_mode.SETTING in updates:
        claude_code_mode.sync_user_settings()
    return changed


def save_service_setting(value: str) -> None:
    """サービスの状態を先にそろえた`loop.service`が、`process_loop_service`の保存値だけを合わせる。  pyfltr: allow-comment"""
    _save_mutable_settings({_config_settings.PROCESS_LOOP_SERVICE_SETTING: value})


def _save_mutable_settings(updates: dict[str, str]) -> bool:
    for key, value in updates.items():
        if key not in _config_settings.MUTABLE_KEY_DEFAULTS:
            raise KeyError(key)
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"{key}はアカウントごとの設定であり、端末の値としては保存できない"),
                next_action=account_setting_guidance(key),
            )
        # CLIの入力は呼び出し元が厳格に検査済みで、ここでは保存済みの表の書き戻しも受ける。  # pyfltr: allow-comment
        _config_settings.validate_mutable_setting(key, value, stored=True)
        config_stage_models.check_new_candidates(key, value)
    updates = {key: _config_settings.normalize_setting(key, value) for key, value in updates.items()}
    updates, budgets_changed = config_accounts.save_payg_budgets(updates)
    updates, defaults = config_defaults.partition_default_values(updates)
    defaults_changed = config_defaults.remove_saved_keys(defaults) or budgets_changed
    env_updates = {key: value for key, value in updates.items() if key in env_values.SECRET_LINE_KEYS}
    env_changed = config_env.save(env_updates) if env_updates else False
    updates = {key: value for key, value in updates.items() if key not in env_updates}
    shared = {key: value for key, value in updates.items() if key in _config_settings.SHARED_SETTING_KEYS}
    path = config_shared_migration.shared_write_path() if shared else None
    shared_changed = env_changed or defaults_changed
    if path is not None and shared:
        shared_changed = _save_shared_settings(path, shared) or shared_changed
        updates = {key: value for key, value in updates.items() if key not in shared}
    if not updates:
        return shared_changed
    local_path = _config_settings.config_file_path()
    with _config_settings.local_config_lock(local_path):
        config = _config_settings.load_config_strict()
        local_updates = dict(updates)
        if all(config.get(key) == value for key, value in local_updates.items()):
            return shared_changed
        _config_settings.write_config_locked(local_path, config | local_updates)
    return True


def clear_mutable_setting(key: str) -> bool:
    """端末の保存値（共有設定を含む）からキーを消して既定値へ戻し、保存内容が変わったかを返す。  pyfltr: allow-comment"""
    if not config_defaults.follows_default(key):
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"{key}はアカウントごとの設定であり、端末の値を持たない"),
                next_action=account_setting_guidance(key),
            )
        raise _next_action.ActionableError(
            Check.DATA.explain(f"{key}は表を持つ設定であり、既定値へ戻すと全ての行を消すため対象外である"),
            next_action=(
                "`atk config repos remove <REPO>`で登録ごとに消す"
                if key in _config_settings.SPLIT_SETTING_KEYS
                else "`atk config set <KEY> --account <ACCOUNT> --clear`でアカウントの行のキーごとに消す"
            ),
        )
    # 既定値の保存はキーの削除になり、サービスの切替などの保存時の処理も同じ経路で通る。  pyfltr: allow-comment
    return save_mutable_settings({key: _config_settings.mutable_setting_default(key)})


def account_setting_guidance(key: str) -> str:
    """アカウントごとの設定を変える入口を案内する文を返す。  pyfltr: allow-comment"""
    return f"atk serveの設定画面の「利用枠」か、`atk config set {key} <VALUE> --account current`で変更する"


def _save_shared_settings(path: pathlib.Path, updates: dict[str, str]) -> bool:
    return config_shared_migration.update_shared_settings(path, lambda current: current | updates)


def resolved_settings(home: pathlib.Path) -> dict[str, str]:
    return {
        **setting_paths(home),
        **{
            key: env_values.public(
                key,
                resolve_for_current_account(key)
                if key in _config_settings.ACCOUNT_SETTING_ENGINE
                else resolve_mutable_setting(key),
            )
            for key in _config_settings.MUTABLE_KEY_DEFAULTS
        },
    }


def _warn_private_notes_typo() -> None:
    wrong_private_notes = _config_settings.config_env_name("private_notes")
    if wrong_private_notes in runtime_environment.environment():
        _outcome.report_warning(
            f"{wrong_private_notes}は保存先の指定に使われません",
            next_action=f"{_private_notes.PRIVATE_NOTES_ENV}を使い、`atk config get private_notes`で保存先を確認してください",
        )


def setting_paths(home: pathlib.Path) -> dict[str, str]:
    _warn_private_notes_typo()
    return {
        "config_dir": str(_config_settings.config_dir()),
        "state_dir": str(_state_paths.state_dir()),
        "data_dir": str(storage_locations.data_dir()),
        "private_notes": str(_private_notes.default_private_notes(home)),
    }


def _cmd_config_show(home: pathlib.Path) -> int:
    human = is_human_terminal()
    stored = _config_settings.load_config_strict()
    local = _config_settings.local_setting_strings(stored)
    shared_path = _config_settings.shared_settings_path(fetch_if_stale=True)
    shared = _config_settings.load_shared_settings(shared_path) if shared_path is not None else {}
    settings = setting_paths(home)
    incomplete = False
    for key in _MUTABLE_KEY_DEFAULTS:
        try:
            account = (
                current_account(_config_settings.ACCOUNT_SETTING_ENGINE[key])
                if key in _config_settings.ACCOUNT_SETTING_ENGINE
                else None
            )
            settings[key] = env_values.public(key, resolve_mutable_setting(key, local=local, shared=shared, account=account))
        except ValueError as error:
            incomplete = True
            repair = (
                error.next_action
                if isinstance(error, _next_action.ActionableError)
                else f"設定ファイルで{key}に関係する値を直して一覧を再表示する"
            )
            _outcome.report_warning(f"{key}の実効値を表示できない: {error}", next_action=repair)
    for key, value in settings.items():
        print(f"{key} {value}")
    if shared_path is not None:
        temporary = usage_settings.temporary_settings()
        active = [
            key
            for key in settings
            if key in shared
            and key not in local
            and key not in _config_settings.ACCOUNT_SETTING_ENGINE
            and key not in temporary
            and not runtime_environment.environment().get(_config_env_name(key))
        ]
        print(f"共有設定ファイル: {shared_path}", file=sys.stderr)
        if active:
            print("共有設定から解決したキー: " + "、".join(active), file=sys.stderr)
        _report_shared_fetch(shared_path)
    if human:
        print(_fast_start_report(), file=sys.stderr)
    return 2 if incomplete else 0


def _fast_start_report() -> str:
    start = config_usage.fast_start_snapshot()
    if start is None:
        return "Codexの速度: 起動時判定の記録なし"
    judged_at = display_time.format_display_iso(start["at"])
    result = f"{start['speed']}（{start['source']}）" if "speed" in start else start["source"]
    return f"Codexの速度: 最後の起動時判定 {result} — {judged_at}、{start['reason']}"


def _cmd_config_clear(args: argparse.Namespace) -> None:
    if args.value is not None:
        raise ValueError(Check.MISTAKE.explain("`--clear`では値を指定しない"))
    if args.key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"変更できない設定キーを指定した: {args.key}"),
            next_action=f"変更可能なキーから選び直す: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}",
        )
    changed = clear_mutable_setting(args.key)
    default = config_defaults.default_value(args.key)
    config_verify.verify_saved_setting(args.key, default)
    shown = env_values.public(args.key, default) or "空文字列"
    result = "保存値を外した" if changed else "保存値は無い"
    _outcome.report_success(f"{result}: {args.key}（既定値: {shown}）{config_verify.override_note(args.key)}")


def _cmd_config_get_account(args: argparse.Namespace) -> None:
    for key in cast(list[str], args.key):
        print(resolve_mutable_setting(key, account=config_accounts.account_target(args.account, key)))


def _cmd_config_set_account(args: argparse.Namespace) -> None:
    if args.key not in _config_settings.ACCOUNT_SETTING_ENGINE:
        raise ValueError(Check.MISTAKE.explain(f"アカウントごとに値を持てないキーである: {args.key}"))
    if args.clear == (args.value is not None):
        raise ValueError(Check.MISTAKE.explain("`--account`では値を指定するか`--clear`を指定する（どちらか一方）"))
    account = config_accounts.account_target(args.account, args.key)
    config_accounts.update_account_setting(account, args.key, None if args.clear else args.value)
    if not args.clear:
        config_verify.verify_saved_setting(args.key, _config_settings.normalize_setting(args.key, args.value), account=account)
    shown = "を消した" if args.clear else f"={args.value}"
    _outcome.report_success(f"アカウント{account}の設定を更新した: {args.key}{shown}")


def _cmd_config_get(args: argparse.Namespace, home: pathlib.Path) -> None:
    if _config_settings.RETIRED_PERMISSIONS.intersection(args.key):
        raise ValueError(Check.MISTAKE.explain(_config_settings.PERMISSION_GUIDANCE))
    if getattr(args, "account", None) is not None:
        try:
            _cmd_config_get_account(args)
        except ValueError as error:
            _outcome.report_failure(str(error), next_action="対象のキーとアカウントの指定を直して再実行する")
            sys.exit(2)
        return
    requested_keys = cast(list[str], args.key)
    settings = resolved_settings(home)
    if "gemini_api_key" in requested_keys:
        raise ValueError(Check.MISTAKE.explain(env_values.GEMINI_MIGRATION))
    unknown_keys = [key for key in requested_keys if key not in settings and key not in _config_settings.MODEL_DEFAULTS]
    if unknown_keys:
        _outcome.report_failure(
            f"未知の設定キーを指定した: {', '.join(unknown_keys)}",
            next_action=f"利用可能なキーから選び直す: {', '.join([*settings, *_config_settings.MODEL_DEFAULTS])}",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    # 工程別モデルのキーは設定ではなく、その工程の現在の候補列を返す。  pyfltr: allow-comment
    settings.update(
        {
            key: config_resolution.stage_model_candidates(key.removesuffix("_model"))[0]
            for key in requested_keys
            if key in _config_settings.MODEL_DEFAULTS
        }
    )
    for key in requested_keys:
        print(settings[key])
    shared_path = _config_settings.shared_settings_path(fetch_if_stale=True)
    if shared_path is not None and any(key in _config_settings.SHARED_FILE_KEYS for key in requested_keys):
        _report_shared_fetch(shared_path)


def _report_shared_fetch(shared_path: pathlib.Path) -> None:
    notes = shared_path.parent
    if not git_sync.has_remote(notes):
        return
    observed = display_time.format_display_time(background_sync.last_fetch_time(notes), unknown="未取得")
    print(f"共有設定の最終取得: {observed}", file=sys.stderr)
    background_sync.warn_if_unhealthy(notes)


def _cmd_config_set(args: argparse.Namespace) -> None:
    account, clear = getattr(args, "account", None), getattr(args, "clear", False)
    if args.key in _config_settings.RETIRED_PERMISSIONS:
        raise ValueError(Check.MISTAKE.explain(_config_settings.PERMISSION_GUIDANCE))
    if args.key == "gemini_api_key":
        raise ValueError(Check.MISTAKE.explain(env_values.GEMINI_MIGRATION))
    if args.key == "gemini_credits_api_key" and not clear:
        print(env_values.GEMINI_NOTICE, file=sys.stderr)
    _reject_stage_model_key(args.key)
    if account is not None or clear:
        try:
            if account is None:
                _cmd_config_clear(args)
            else:
                _cmd_config_set_account(args)
        except ValueError as error:
            action = (
                error.next_action
                if isinstance(error, _next_action.ActionableError)
                else "対象のキーとアカウントの指定を直して再実行する"
            )
            _outcome.report_failure(str(error), next_action=action)
            sys.exit(2)
        return
    if args.value is None:
        _outcome.report_failure(
            "設定する値が無い", next_action=f"`atk config set {args.key} <VALUE>`で値を指定する", check=Check.MISTAKE
        )
        sys.exit(2)
    if args.key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        _outcome.report_failure(
            f"変更できない設定キーを指定した: {args.key}",
            next_action=f"変更可能なキーから選び直す: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    if args.key in _config_settings.ACCOUNT_SETTING_ENGINE:
        _outcome.report_failure(
            f"{args.key}はアカウントごとの設定であり、端末の値としては保存できない",
            next_action=account_setting_guidance(args.key),
            check=Check.MISTAKE,
        )
        sys.exit(2)
    try:
        _config_settings.validate_mutable_setting(args.key, args.value)
    except ValueError as error:
        _outcome.report_failure(
            f"設定値の書式が不正である。{error}",
            next_action=f"受理可能書式の値で`atk config set {args.key} <VALUE>`を再実行する",
        )
        sys.exit(2)
    value = _config_settings.normalize_setting(args.key, args.value)
    save_mutable_settings({args.key: value})
    config_verify.verify_saved_setting(args.key, value)
    following = ""
    if config_defaults.is_default_value(args.key, value):
        following = f"（既定値と同じため保存値を外した）{config_verify.override_note(args.key)}"
    _outcome.report_success(f"設定を更新した: {args.key}={env_values.public(args.key, value)}{following}")
    if args.key == auth_store.SETTING and value == "true":
        _show_passkeys()


def _show_passkeys() -> None:
    """有効にした時に登録済みのパスキーを示し、覚えのない登録に気付けるようにする。  pyfltr: allow-comment"""
    print("ログインできるパスキー（覚えのないものがあれば、atk serveの設定画面で削除する）:")
    for item in auth_store.passkey_list()["items"]:
        created = display_time.format_display_time(item["created_at"])
        print(f"  {item['name']}（登録: {created}、開くURLのホスト名: {item['rp_id']}）")


def _reject_stage_model_key(key: str) -> None:
    """撤去した工程別モデルの設定を指定したら、移行の案内を示して終了2で終える。  pyfltr: allow-comment"""
    if key in _config_settings.MODEL_DEFAULTS:
        _outcome.report_failure(
            f"{key}の代わりに{key}sを指定してください。{_config_settings.STAGE_MODEL_GUIDANCE}",
            next_action="`atk config usage`で現在の候補を確認する",
            check=Check.MISTAKE,
        )
        sys.exit(2)


def parse_stage_model_candidates(value: str) -> list[tuple[str, str, str]]:
    _config_settings.validate_stage_model_candidates(value)
    return [
        (engine, model, effort or "medium")
        for engine, model, effort in (config_stage_models.parse_stage_model(candidate) for candidate in value.split(","))
    ]


def parse_unresolved_model_candidates(model_type: str, *, launch_kind: str | None = None) -> list[tuple[str, str, str]]:
    if model_type in _config_settings.MODEL_TYPES:
        value, origin = config_resolution.stage_model_candidates(model_type, launch_kind=launch_kind)
        candidates = parse_stage_model_candidates(value)
        if model_type == "orchestrate" and launch_kind == "delegate" and origin not in {"user", "temporary"}:
            candidates.sort(key=lambda candidate: candidate[0] == "codex")
        return candidates
    try:
        return parse_stage_model_candidates(model_type)
    except ValueError as error:
        available = list(_config_settings.MODEL_TYPES)
        raise ValueError(
            Check.MISTAKE.explain(
                f"unknown model_type: {model_type} "
                f"(available: {', '.join(available)}; or pass candidates like codex:gpt-6-sol/medium)"
            )
        ) from error


def resolve_catalog(
    candidates: list[tuple[str, str, str]], *, catalog: list[dict[str, Any]] | None = None
) -> list[tuple[str, str, str]]:
    """候補中のCodex系列名を実行時の完全IDへ解決する。"""
    if codex_models.needs_catalog(candidates):
        active_catalog = catalog if catalog is not None else codex_models.list_models()
        return codex_models.resolve_candidates(candidates, active_catalog)
    return candidates


def resolve_available_catalog(
    candidates: list[tuple[str, str, str]],
) -> tuple[list[tuple[str, str, str]], dict[tuple[str, str, str], str]]:
    """候補中のCodex系列名を解決し、解決できない候補だけを外して残りと外した理由を返す。  pyfltr: allow-comment"""
    if not codex_models.needs_catalog(candidates):
        return candidates, {}
    catalog: list[dict[str, Any]] = []
    catalog_error = None
    try:
        catalog = codex_models.list_models()
    except ValueError as error:
        catalog_error = str(error)
    resolved, excluded = codex_models.resolve_available(candidates, catalog, catalog_error=catalog_error)
    return [candidate for _original, candidate in resolved], excluded


def resolve_model_candidates(model_type: str, *, catalog: list[dict[str, Any]] | None = None) -> list[tuple[str, str, str]]:
    """Codex系列名を実行時の完全IDへ解決して工程別の候補を返す。"""
    return resolve_catalog(parse_unresolved_model_candidates(model_type), catalog=catalog)


_ACCOUNT_HELP = (
    "アカウントごとの値を読み書きする。`codex:<識別子>`か、そのキーのengineで直近に観測したアカウントを指す`current`。"
    "対象キー: " + "、".join(_config_settings.ACCOUNT_SETTING_ENGINE)
)


def build_parser(config: argparse.ArgumentParser) -> None:
    sub = _atk_help.add_subcommands(config, dest="config_subcommand", required=False)
    config_usage.build_parser(sub)
    _atk_help.add_command(sub, "show", **_atk_help.HELP["atk config show"])
    _atk_help.add_command(sub, "list", **_atk_help.HELP["atk config list"])
    for name in ("snapshot", "update"):
        parser = _atk_help.add_command(sub, name, **_atk_help.HELP[f"atk config {name}"])
        if name == "update":
            parser.add_argument("--wallet-rpc", action="store_true", help=argparse.SUPPRESS)
        if name == "snapshot":
            parser.add_argument("--read-only", action="store_true", help="設定を変更または保存せずに読み取る。")
            parser.add_argument("--observe-model-catalog", action="store_true", help="実行系が返すモデル候補を取得する。")
            parser.add_argument("--observe-usage", action="store_true", help="読み取り専用で利用枠の観測も更新する。")
    for name in ("add", "remove"):
        array = _atk_help.add_command(sub, name, **_atk_help.HELP[f"atk config {name}"])
        array.add_argument("key", metavar="KEY", help="JSON配列型の設定キー。")
        array.add_argument("value", metavar="VALUE", help="追加・削除する要素1件。")
    config_repositories_cli.build_parser(sub)
    get = _atk_help.add_command(sub, "get", **_atk_help.HELP["atk config get"])
    get.add_argument("key", metavar="KEY", nargs="+", help="取得する1件以上のキー（config showの出力キーと同一）。")
    get.add_argument("--account", metavar="ACCOUNT", help=_ACCOUNT_HELP)
    set_ = _atk_help.add_command(sub, "set", **_atk_help.HELP["atk config set"])
    set_.add_argument("key", metavar="KEY", help=f"変更可能なキー: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}")
    set_.add_argument(
        "value", metavar="VALUE", nargs="?", help="設定する値。工程別モデルの候補はASCIIカンマ区切りで試す順に指定する。"
    )
    set_.add_argument("--account", metavar="ACCOUNT", help=_ACCOUNT_HELP)
    set_.add_argument(
        "--clear",
        action="store_true",
        help="KEYの保存値（共有設定を含む）を消し、既定値へ戻す。`--account`と組むとその行からKEYの値を消す。",
    )
    config_approvals.build_parser(sub)
    engine_order = _atk_help.add_command(sub, "engine-order", **_atk_help.HELP["atk config engine-order"])
    engine_order.add_argument(
        "engine_order", metavar="NAME", nargs="*", help="受け付けるが使わない（撤去した操作の案内だけを示す）。"
    )


def dispatch(
    args: argparse.Namespace,
    home: pathlib.Path,
    *,
    refresh: Callable[..., None] | None = None,
    observe_usage: Callable[[], Any] | None = None,
) -> int:
    sub = getattr(args, "config_subcommand", None) or "show"
    try:
        if sub in {"usage", "allocation", "temporary"}:
            config_usage.dispatch(args, resolve=resolve_mutable_setting, refresh=refresh)
        elif sub in {"show", "list"}:
            return _cmd_config_show(home)
        elif sub == "snapshot":
            read_only = getattr(args, "read_only", False)
            if getattr(args, "observe_model_catalog", False):
                if not read_only:
                    raise ValueError(Check.MISTAKE.explain("--observe-model-catalogには--read-onlyが必要です"))
                config_stage_models.refresh_model_catalogs()
            if getattr(args, "observe_usage", False):
                if not read_only:
                    raise ValueError(Check.MISTAKE.explain("--observe-usageには--read-onlyが必要です"))
                if observe_usage is not None:
                    observe_usage()
            print(json.dumps(config_screen.settings_snapshot(home)))
        elif sub == "update":
            payload = json.load(sys.stdin.buffer)
            if not isinstance(payload, dict):
                raise ValueError(Check.MISTAKE.explain("標準入力に設定操作のJSONオブジェクトを指定してください"))
            if getattr(args, "wallet_rpc", False):
                print(json.dumps(payg_remote.dispatch(payload)))
                return 0
            try:
                config_screen.update_settings(payload)
                _outcome.report_success("設定操作を適用した")
            except config_defaults.SettingOverriddenError as error:
                _outcome.report_success(f"設定操作を適用した（{error.reason}）")
        elif sub == "get":
            _cmd_config_get(args, home)
        elif sub == "engine-order":
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"`atk config engine-order`は撤去した。{_config_settings.STAGE_MODEL_GUIDANCE}"),
                next_action="`atk config usage`で現在の候補を確認する",
            )
        elif sub == config_approvals.SUBCOMMAND:
            return config_approvals.cmd_approval_request(args)
        elif sub in {"add", "remove"}:
            _cmd_config_array(args, remove=sub == "remove")
        elif sub == "repos":
            config_repositories_cli.dispatch(args)
        else:
            _cmd_config_set(args)
    except ValueError as error:
        next_action = (
            error.next_action
            if isinstance(error, _next_action.ActionableError)
            else "`atk config show`で現在値を確認し、`atk config set <KEY> <VALUE>`で不正な値を直して再実行する"
        )
        if sub == "repos" and getattr(args, "publisher", None) is not None:
            next_action = (
                "atk config repos listで登録を確認し、未登録ならatk config repos addで登録する。"
                "エージェントは移転の指示がある時だけ--user-instructionを付ける"
            )
        _outcome.report_failure(str(error), next_action=next_action)
        return 2
    return 0


def _cmd_config_array(args: argparse.Namespace, *, remove: bool) -> None:
    value = config_screen.array_setting_update(args.key, args.value, remove=remove)
    if value is None:
        _outcome.report_success(f"既に登録されているため変更しない: {args.value}")
    else:
        _cmd_config_set(argparse.Namespace(key=args.key, value=value))

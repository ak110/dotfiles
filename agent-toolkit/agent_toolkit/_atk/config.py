from __future__ import annotations

import argparse
import contextlib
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
from agent_toolkit._atk.config_keys import CONNECTION_KINDS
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
    MODEL_TYPES,
    ConfiguredRepository,
    atomic_write,
    config_environment_variable_names,
    mutable_setting_default,
    parse_remote_hosts,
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
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import auth_store, config_accounts, config_local_migration, config_values, git_sync
lazy from agent_toolkit._atk.loop_state import service as _loop_service
lazy from agent_toolkit._atk.wi import background_sync, sync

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
    "repository_branch_settings",
    "resolve_configured_repositories",
    "resolve_for_current_account",
    "resolve_mutable_setting",
    "serve_default_port",
    "target_key",
]


_ACCOUNT_REPAIR = "対象のキーとアカウントの指定を直して再実行する"


def save_mutable_settings(updates: dict[str, str]) -> bool:
    key = _config_settings.PROCESS_LOOP_SERVICE_SETTING
    with auth_store.enabling() if updates.get(auth_store.SETTING) == "true" else contextlib.nullcontext():
        if key in updates:
            _config_settings.validate_mutable_setting(key, updates[key])
            with _loop_service.saving(_config_settings.normalize_setting(key, updates[key])) as restore:
                try:
                    changed = _save_mutable_settings(updates)
                except BaseException as error:
                    _loop_service.undo(restore, error)
                    raise
        else:
            changed = _save_mutable_settings(updates)
    if claude_code_mode.SETTING in updates:
        claude_code_mode.sync_user_settings()
    return changed


def save_service_setting(value: str) -> None:
    _save_mutable_settings({_config_settings.PROCESS_LOOP_SERVICE_SETTING: value})


def _reject_provider_conflicts(updates: dict[str, str]) -> None:
    given = {key for key in _config_settings.PROVIDER_KEYS if updates.get(key)}
    if not given:
        return
    providers = {key: updates.get(key, resolve_mutable_setting(key)) for key in _config_settings.PROVIDER_KEYS}
    for key, message in config_values.provider_conflicts(providers).items():
        if key in given:
            raise ValueError(Check.MISTAKE.explain(message))


def _save_mutable_settings(updates: dict[str, str]) -> bool:
    for key, value in updates.items():
        if key not in _config_settings.MUTABLE_KEY_DEFAULTS:
            raise KeyError(key)
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"{key}はアカウントごとの設定であり、端末の値としては保存できない"),
                next_action=account_setting_guidance(key),
            )
        _config_settings.validate_mutable_setting(key, value, stored=True)
        config_stage_models.check_new_candidates(key, value)
    updates = {key: _config_settings.normalize_setting(key, value) for key, value in updates.items()}
    _reject_provider_conflicts(updates)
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


def check_clearable(key: str) -> None:
    if not config_defaults.follows_default(key):
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"{key}はアカウントごとの設定であり、端末の値を持たない"),
                next_action=account_setting_guidance(key),
            )
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"{key}は表を持つ設定であり、既定値へ戻すと全ての行を消すため対象外である"),
            next_action=(
                "`atk config repos remove <REPO>`で登録ごとに消す"
                if key in _config_settings.SPLIT_SETTING_KEYS
                else "`atk config set <KEY> --account <ACCOUNT> --clear`でアカウントの行のキーごとに消す"
            ),
        )


def clear_mutable_setting(key: str) -> bool:
    check_clearable(key)
    return save_mutable_settings({key: _config_settings.mutable_setting_default(key)})


def account_setting_guidance(key: str) -> str:
    return f"atk serveの設定画面の「接続・利用枠」か、`atk config set {key} <VALUE> --account current`で変更する"


def _save_shared_settings(path: pathlib.Path, updates: dict[str, str]) -> bool:
    changed = config_shared_migration.update_shared_settings(
        path,
        lambda current: current | updates,
        defer_accounts="account_settings" in updates,
    )
    if _config_settings.SHARED_COPY.keys & updates.keys():
        config_local_migration.copy_saved_weekly(path)
    return changed


def _public_setting(key: str) -> str:
    return env_values.public(
        key,
        resolve_for_current_account(key) if key in _config_settings.ACCOUNT_SETTING_ENGINE else resolve_mutable_setting(key),
    )


def _warn_unused_environment() -> None:
    for old, renamed in _config_settings.RENAMED_KEYS.items():
        if (name := _config_settings.config_env_name(old)) in runtime_environment.environment():
            _outcome.report_warning(
                f"環境変数{name}は改名したため使われません",
                next_action=f"{_config_settings.config_env_name(renamed.name)}で指定してください",
            )
    wrong_private_notes = _config_settings.config_env_name("private_notes")
    if wrong_private_notes in runtime_environment.environment():
        _outcome.report_warning(
            f"{wrong_private_notes}は保存先の指定に使われません",
            next_action=f"{_private_notes.PRIVATE_NOTES_ENV}を使い、`atk config get private_notes`で保存先を確認してください",
        )


def setting_paths(home: pathlib.Path) -> dict[str, str]:
    _warn_unused_environment()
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
            repair = for_error(error, known=f"設定ファイルで{key}に関係する値を直して一覧を再表示する")
            _outcome.report_warning(f"{key}の実効値を表示できない: {error}", next_action=repair)
    for key, value in settings.items():
        print(f"{key} {value}")
    if shared_path is not None:
        temporary = usage_settings.temporary_settings()
        active = [
            key
            for key in settings
            if key in shared
            and (key in _config_settings.SHARED_SETTING_KEYS or key not in local)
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
    changed = clear_mutable_setting(args.key)
    default = config_defaults.default_value(args.key)
    config_verify.verify_saved_setting(args.key, default)
    shown = env_values.public(args.key, default) or "空文字列"
    result = "既定値へ戻した" if changed else "既定値のまま"
    _outcome.report_success(f"{result}: {args.key}（既定値: {shown}）{config_verify.override_note(args.key)}")


def _cmd_config_get_account(args: argparse.Namespace) -> None:
    for key in cast(list[str], args.key):
        print(resolve_mutable_setting(key, account=config_accounts.account_target(args.account, key)))


def _cmd_config_set_account(args: argparse.Namespace) -> None:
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
            _outcome.report_failure(str(error), next_action=for_error(error, known=_ACCOUNT_REPAIR))
            sys.exit(2)
        return
    requested_keys = cast(list[str], args.key)
    settings = setting_paths(home)
    if "gemini_api_key" in requested_keys:
        raise ValueError(Check.MISTAKE.explain(env_values.GEMINI_MIGRATION))
    for key in requested_keys:
        _config_settings.check_renamed(key)
    available = [*settings, *_config_settings.MUTABLE_KEY_DEFAULTS, *_config_settings.MODEL_DEFAULTS]
    unknown_keys = [key for key in requested_keys if key not in available]
    if unknown_keys:
        _outcome.report_failure(
            f"未知の設定キーを指定した: {', '.join(unknown_keys)}",
            next_action=f"利用可能なキーから選び直す: {', '.join(available)}",
            check=Check.MISTAKE,
        )
        sys.exit(2)
    settings.update({key: _public_setting(key) for key in requested_keys if key in _config_settings.MUTABLE_KEY_DEFAULTS})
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
    shared = False
    with git_sync.continue_undecided():
        shared = git_sync.sharing_target(notes) is not None
    if not shared:
        return
    observed = display_time.format_display_time(sync.last_pull_time(notes), unknown="未取得")
    print(f"共有設定の最終取得: {observed}", file=sys.stderr)
    background_sync.warn_if_unhealthy(notes)


def validate_set(key: str, value: str | None, *, account: str | None = None, clear: bool = False) -> None:
    if key in _config_settings.RETIRED_PERMISSIONS:
        raise ValueError(Check.MISTAKE.explain(_config_settings.PERMISSION_GUIDANCE))
    if key == "gemini_api_key":
        raise ValueError(Check.MISTAKE.explain(env_values.GEMINI_MIGRATION))
    _config_settings.check_renamed(key)
    if key in _config_settings.MODEL_DEFAULTS:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"{key}の代わりに{key}sを指定してください。{_config_settings.STAGE_MODEL_GUIDANCE}"),
            next_action="`atk config usage`で現在の候補を確認する",
        )
    if account is not None:
        if key not in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                Check.MISTAKE.explain(f"アカウントごとに値を持てないキーである: {key}"), next_action=_ACCOUNT_REPAIR
            )
        if clear == (value is not None):
            raise _next_action.ActionableError(
                Check.MISTAKE.explain("`--account`では値を指定するか`--clear`を指定する（どちらか一方）"),
                next_action=_ACCOUNT_REPAIR,
            )
        return
    if clear and value is not None:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain("`--clear`では値を指定しない"),
            next_action=f"既定値へ戻すなら`atk config set {key} --clear`、値を変えるなら`--clear`を外して再実行する",
        )
    if not clear and value is None:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain("設定する値が無い"), next_action=f"`atk config set {key} <VALUE>`で値を指定する"
        )
    if key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"変更できない設定キーを指定した: {key}"),
            next_action=f"変更可能なキーから選び直す: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}",
        )
    if value is None:
        check_clearable(key)
        return
    if key in _config_settings.ACCOUNT_SETTING_ENGINE:
        raise _next_action.ActionableError(
            Check.MISTAKE.explain(f"{key}はアカウントごとの設定であり、端末の値としては保存できない"),
            next_action=account_setting_guidance(key),
        )
    try:
        _config_settings.validate_mutable_setting(key, value)
    except ValueError as error:
        raise _next_action.ActionableError(
            f"設定値の書式が不正である。{error}",
            next_action=for_error(error, known=f"受理可能書式の値で`atk config set {key} <VALUE>`を再実行する"),
        ) from error


def _cmd_config_set(args: argparse.Namespace) -> None:
    account, clear = getattr(args, "account", None), getattr(args, "clear", False)
    validate_set(args.key, args.value, account=account, clear=clear)
    if args.key == "gemini_credits_api_key" and not clear:
        print(env_values.GEMINI_NOTICE, file=sys.stderr)
    if account is not None or clear:
        try:
            if account is None:
                _cmd_config_clear(args)
            else:
                _cmd_config_set_account(args)
        except ValueError as error:
            _outcome.report_failure(str(error), next_action=for_error(error, known=_ACCOUNT_REPAIR))
            sys.exit(2)
        return
    value = _config_settings.normalize_setting(args.key, args.value)
    save_mutable_settings({args.key: value})
    config_verify.verify_saved_setting(args.key, value)
    following = ""
    if config_defaults.unsaved_default(args.key, value):
        following = f"（既定値と同じため保存値を外した）{config_verify.override_note(args.key)}"
    _outcome.report_success(f"設定を更新した: {args.key}={env_values.public(args.key, value)}{following}")
    if args.key == auth_store.SETTING and value == "true":
        _show_passkeys()


def _show_passkeys() -> None:
    print("ログインできるパスキー（覚えのないものがあれば、atk serveの設定画面で削除する）:")
    for item in auth_store.passkey_list()["items"]:
        created = display_time.format_display_time(item["created_at"])
        print(f"  {item['name']}（登録: {created}、開くURLのホスト名: {item['rp_id']}）")


def parse_stage_model_candidates(value: str) -> list[tuple[str, str, str]]:
    _config_settings.validate_stage_model_candidates(value)
    return [
        (engine, model, effort or "medium")
        for engine, model, effort in (config_stage_models.parse_stage_model(candidate) for candidate in value.split(","))
    ]


def parse_unresolved_model_candidates(
    model_type: str, *, launch_kind: str | None = None, cli: bool = False
) -> list[tuple[str, str, str]]:
    if model_type in _config_settings.MODEL_TYPES:
        value, origin = config_resolution.stage_model_candidates(model_type, launch_kind=launch_kind, cli=cli)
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
    if codex_models.needs_catalog(candidates):
        active_catalog = catalog if catalog is not None else codex_models.list_models()
        return codex_models.resolve_candidates(candidates, active_catalog)
    return candidates


def resolve_available_catalog(
    candidates: list[tuple[str, str, str]],
) -> tuple[list[tuple[str, str, str]], dict[tuple[str, str, str], str]]:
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


_ACCOUNT_HELP = (
    "アカウントごとの値を読み書きする。`codex:<識別子>`か、そのキーのエンジンで直近に観測したアカウントを指す`current`。"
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
            parser.add_argument(
                "--observe-model-catalog", action="store_true", help="実行系が返すモデル候補を取得する（`--read-only`が必須）。"
            )
            parser.add_argument("--observe-usage", action="store_true", help="利用枠の観測も更新する（`--read-only`が必須）。")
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


def dispatch(
    args: argparse.Namespace,
    home: pathlib.Path,
    *,
    refresh: Callable[..., None] | None = None,
    observe_usage: Callable[[], Any] | None = None,
) -> int:
    sub = getattr(args, "config_subcommand", None) or "show"
    try:
        operation = json.load(sys.stdin.buffer) if sub == "update" else None
        approved_budgets = config_approvals.authorize(args, operation)
        if sub in {"usage", "allocation", "temporary"}:
            config_usage.dispatch(args, resolve=resolve_mutable_setting, refresh=refresh, approved_budgets=approved_budgets)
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
            payload = config_screen.settings_operation(operation)
            if getattr(args, "wallet_rpc", False):
                print(json.dumps(payg_remote.dispatch(payload)))
                return 0
            try:
                config_screen.update_settings(payload, approved_budgets=approved_budgets)
                _outcome.report_success("設定操作を適用した")
            except config_defaults.SettingOverriddenError as error:
                _outcome.report_success(f"設定操作を適用した（{error.reason}）")
        elif sub == "get":
            _cmd_config_get(args, home)
        elif sub == config_approvals.SUBCOMMAND:
            return config_approvals.cmd_approval_request(args)
        elif sub in {"add", "remove"}:
            _cmd_config_array(args, remove=sub == "remove")
        elif sub == "repos":
            config_repositories_cli.dispatch(args)
        else:
            _cmd_config_set(args)
    except ValueError as error:
        hint = "今の値は`atk config show`、登録は`atk config repos list`で確かめる"
        if sub == "repos" and getattr(args, "publisher", None) is not None:
            hint = (
                "登録は`atk config repos list`で確かめ、未登録なら`atk config repos add`で登録する。"
                "エージェントは移転の指示がある時だけ`--user-instruction`を付ける"
            )
        _outcome.report_failure(str(error), next_action=for_error(error, hint=hint))
        return 2
    return 0


def _cmd_config_array(args: argparse.Namespace, *, remove: bool) -> None:
    value = config_screen.array_setting_update(args.key, args.value, remove=remove)
    if value is None:
        _outcome.report_success(f"既に登録されているため変更しない: {args.value}")
    else:
        _cmd_config_set(argparse.Namespace(key=args.key, value=value))

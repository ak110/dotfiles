from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
import sys
from collections.abc import Callable
from typing import Any, cast

from agent_toolkit._atk import claude_code_mode, config_env, config_repositories_cli, config_shared_migration, config_usage
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import help_text as _atk_help
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.config_resolution import (
    codex_reserve_margin,
    connection_order,
    connections_configured,
    current_account,
    legacy_account_settings,
    mutable_setting_source,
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
    effort,
    env_values,
    model_catalog,
    runtime_environment,
    storage_locations,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._atk import codex_provider_check, config_accounts, config_local_migration, git_sync
lazy from agent_toolkit._atk.wi import background_sync
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._git import remote as git_remote

__all__ = [
    "CONNECTION_KINDS",
    "ConfiguredRepository",
    "MODEL_TYPES",
    "_MUTABLE_KEY_DEFAULTS",
    "_config_env_name",
    "_config_file_path",
    "atomic_write",
    "codex_reserve_margin",
    "config_environment_variable_names",
    "connection_order",
    "connections_configured",
    "mutable_setting_default",
    "parse_remote_hosts",
    "current_account",
    "legacy_account_settings",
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
        # 循環を避けるため、使う時だけ読み込む。  # pyfltr: allow-comment
        from agent_toolkit._atk.loop import service as _loop_service  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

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


def _save_mutable_settings(updates: dict[str, str]) -> bool:
    for key, value in updates.items():
        if key not in _config_settings.MUTABLE_KEY_DEFAULTS:
            raise KeyError(key)
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                f"{key}はアカウントごとの設定であり、端末の値としては保存できない", next_action=account_setting_guidance(key)
            )
        _config_settings.validate_mutable_setting(key, value)
    updates = {key: _config_settings.normalize_setting(key, value) for key, value in updates.items()}
    updates, defaults = _partition_default_values(updates)
    defaults_changed = _remove_saved_keys(defaults)
    env_updates = {key: value for key, value in updates.items() if key in env_values.SETTING_FILES}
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


def follows_default(key: str) -> bool:
    """既定値と同じ値を保存せず、`--clear`で既定値へ戻せるキーかを返す。

    アカウントごとの設定は端末の値を持たない。表を持つ設定は既定値が空の表であり、戻すと全ての行を消すため除く。
    pyfltr: allow-comment
    """
    return (
        key in _config_settings.MUTABLE_KEY_DEFAULTS
        and key not in _config_settings.ACCOUNT_SETTING_ENGINE
        and key not in _TABLE_SETTING_KEYS
    )


_TABLE_SETTING_KEYS = _config_settings.SPLIT_SETTING_KEYS | {"account_settings"}


def _partition_default_values(updates: dict[str, str]) -> tuple[dict[str, str], frozenset[str]]:
    """正規化済みの更新を、書き込む値と既定値と同じ値のキーへ分ける。

    既定値と同じ値を書くと既定値を固定し、後で既定値を変えてもそのホストだけ古い値で動くため、キーを消して既定値に従わせる。
    pyfltr: allow-comment
    """
    defaults = frozenset(
        key
        for key, value in updates.items()
        if follows_default(key)
        and value == _config_settings.normalize_setting(key, _config_settings.mutable_setting_default(key))
    )
    return {key: value for key, value in updates.items() if key not in defaults}, defaults


def _remove_saved_keys(keys: frozenset[str]) -> bool:
    """端末の設定ファイルと共有設定からキーを消し、保存内容が変わったかを返す。  pyfltr: allow-comment"""
    if not keys:
        return False
    changed = False
    shared_keys = keys & _config_settings.SHARED_SETTING_KEYS
    if shared_keys and (path := config_shared_migration.shared_write_path()) is not None:
        changed = config_shared_migration.update_shared_settings(
            path, lambda current: {key: value for key, value in current.items() if key not in shared_keys}
        )
    local_path = _config_settings.config_file_path()
    with _config_settings.local_config_lock(local_path):
        config = _config_settings.load_config_strict()
        if keys & config.keys():
            _config_settings.write_config_locked(local_path, {key: value for key, value in config.items() if key not in keys})
            changed = True
    return changed


def clear_mutable_setting(key: str) -> bool:
    """端末の保存値（共有設定を含む）からキーを消して既定値へ戻し、保存内容が変わったかを返す。  pyfltr: allow-comment"""
    if not follows_default(key):
        if key in _config_settings.ACCOUNT_SETTING_ENGINE:
            raise _next_action.ActionableError(
                f"{key}はアカウントごとの設定であり、端末の値を持たない", next_action=account_setting_guidance(key)
            )
        raise _next_action.ActionableError(
            f"{key}は表を持つ設定であり、既定値へ戻すと全ての行を消すため対象外である",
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
    return f"atk serveの利用枠画面の「アカウントの設定」か、`atk config set {key} <VALUE> --account current`で変更する"


def _save_shared_settings(path: pathlib.Path, updates: dict[str, str]) -> bool:
    return config_shared_migration.update_shared_settings(path, lambda current: current | updates)


def resolved_settings(home: pathlib.Path) -> dict[str, str]:
    return {
        **_setting_paths(home),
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


def _setting_paths(home: pathlib.Path) -> dict[str, str]:
    _warn_private_notes_typo()
    return {
        "config_dir": str(_config_settings.config_dir()),
        "state_dir": str(_state_paths.state_dir()),
        "data_dir": str(storage_locations.data_dir()),
        "private_notes": str(_private_notes.default_private_notes(home)),
    }


_UNKNOWN_CANDIDATE_NEXT_ACTION = "意図した名前か確認し、誤記なら同じキーへ`atk config set <KEY> <VALUE>`で設定し直す"

"""実行系の一覧と異なる候補の警告に添える次の操作。"""


def _codex_names() -> model_catalog.Catalog:
    catalog = [item for item in codex_models.list_models() if not item.get("hidden")]
    names: model_catalog.Catalog = {}
    for item in catalog:
        model = item.get("model") or item.get("id")
        if isinstance(model, str) and model:
            raw = item.get("supportedReasoningEfforts")
            names[model] = (
                sorted(
                    {
                        level
                        for entry in raw
                        if isinstance(entry, dict) and isinstance(level := entry.get("reasoningEffort"), str)
                    }
                )
                if isinstance(raw, list)
                else None
            )
    for family in codex_models.FAMILIES:
        try:
            model = codex_models.latest_model(family, catalog)
        except ValueError:
            continue
        if model in names:
            names[family] = names[model]
    return names


_MODEL_CATALOGS = {"codex": lambda: model_catalog.get("codex", _codex_names), "agy": effort.agy_models}
_MODEL_CATALOG_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def refresh_model_catalogs() -> None:
    for load in _MODEL_CATALOGS.values():
        try:
            load()
        except _MODEL_CATALOG_ERRORS:
            continue


def _stage_model_candidate_warnings(key: str, value: str) -> list[tuple[str, str]]:
    warnings: list[tuple[str, str]] = []
    if key not in _config_settings.MODEL_DEFAULTS:
        return warnings
    catalogs: dict[str, model_catalog.Catalog | None] = {}
    for candidate in value.split(","):
        engine, model, level = _parse_stage_model(candidate)
        if engine == "opencode":
            continue
        if engine in _MODEL_CATALOGS and engine not in catalogs:
            try:
                catalogs[engine] = _MODEL_CATALOGS[engine]()
            except _MODEL_CATALOG_ERRORS as error:
                catalogs[engine] = None
                reason = " ".join(redact_secrets(str(error)).split())
                action = (
                    error.next_action
                    if isinstance(error, _next_action.ActionableError)
                    else f"このホストで{engine}のCLIと認証を確認して一覧を再取得してください"
                )
                warnings.append((f"このホストの{engine}の一覧を取得できず、候補を確かめていません。理由: {reason}", action))
        catalog = catalogs.get(engine)
        if catalog is not None and model not in catalog and not (engine == "codex" and model in codex_models.FAMILIES):
            warnings.append(
                (
                    f"設定キー`{key}`の候補`{candidate}`のモデル名`{model}`は、このホストの{engine}から取得した一覧にありません",
                    _UNKNOWN_CANDIDATE_NEXT_ACTION,
                )
            )
        levels = catalog.get(model) if catalog is not None else None
        allowed = effort.ORDER if levels is None else levels
        if level is not None and level not in allowed:
            accepted = ", ".join(allowed) or "なし"
            warnings.append(
                (
                    f"設定キー`{key}`の候補`{candidate}`のeffort`{level}`は、確認できる値（{accepted}）にありません",
                    _UNKNOWN_CANDIDATE_NEXT_ACTION,
                )
            )
    return warnings


def _cmd_config_show(home: pathlib.Path) -> int:
    human = is_human_terminal()
    stored = _config_settings.load_config_strict()
    local = _config_settings.local_setting_strings(stored)
    shared_path = _config_settings.shared_settings_path(fetch_if_stale=True)
    shared = _config_settings.load_shared_settings(shared_path) if shared_path is not None else {}
    settings = _setting_paths(home)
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
            action = (
                error.next_action
                if isinstance(error, _next_action.ActionableError)
                else f"設定ファイルで{key}に関係する値を直して一覧を再表示する"
            )
            _outcome.report_warning(f"{key}の実効値を表示できない: {error}", next_action=action)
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
    if human and settings.get("codex_fast_mode") == "auto":
        print(_auto_fast_report(), file=sys.stderr)
    return 2 if incomplete else 0


def _auto_fast_report() -> str:
    start = config_usage.fast_start_snapshot()
    if start is None:
        return "Codex自動速度: 起動時判定の記録なし"
    judged_at = display_time.format_display_iso(start["at"])
    result = f"{start['speed']}（{start['source']}）" if "speed" in start else start["source"]
    return f"Codex自動速度: 最後の起動時判定 {result} — {judged_at}、{start['reason']}"


def _report_candidate_warnings(warnings: list[tuple[str, str]]) -> None:
    grouped: dict[str, list[str]] = {}
    for message, action in warnings:
        grouped.setdefault(action, []).append(message)
    for action, messages in grouped.items():
        message = ("\n" + _outcome.WARNING_PREFIX).join(messages)
        _outcome.report_warning(message, next_action=action)


def _repository_scopes() -> dict[str, str]:
    """共有していない登録だけを、保存先の説明とともに返す。  pyfltr: allow-comment"""
    try:
        scopes = _config_settings.repository_scopes()
    except ValueError:
        return {}
    return {repo: _config_settings.REPOSITORY_SCOPE_LABELS[scope] for repo, scope in scopes.items() if scope != "shared"}


def _shared_settings_identity(path: pathlib.Path) -> str | None:
    directory = path.parent
    branch = git_command.optional_stdout(["symbolic-ref", "-q", "HEAD"], directory)
    if not branch:
        return None
    upstream = git_command.optional_stdout(
        ["for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)", branch.strip()], directory
    )
    if not upstream:
        return None
    remote, _, ref = upstream.rstrip("\n").partition("\0")
    if not remote or remote == "." or not ref:
        return None
    url = git_command.optional_stdout(["remote", "get-url", "--push", "--", remote], directory)
    if not url:
        return None
    try:
        location = git_remote.parse_remote_location(url)
    except ValueError:
        return None
    if not location.hostname or location.protocol not in (None, "http", "https", "ssh"):
        return None
    default_port = {None: 22, "ssh": 22, "http": 80, "https": 443}[location.protocol]
    endpoint = None if location.port in (None, default_port) else (location.protocol, location.port)
    identity = (location.hostname.lower(), endpoint, location.project_path, ref, path.name)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _current_model_values(
    *, local: dict[str, str] | None = None, shared: dict[str, str] | None = None, strict: bool = False
) -> dict[str, str]:
    values: dict[str, str] = {}
    for key in _config_settings.ENGINE_ORDER_KEYS:
        try:
            values[key] = resolve_mutable_setting(key, local=local, shared=shared)
        except ValueError:
            if strict:
                raise
            values[key] = _config_settings.MODEL_DEFAULTS[key]
    return values


def resolved_engine_orders(
    *, local: dict[str, str] | None = None, shared: dict[str, str] | None = None
) -> dict[str, dict[str, str]]:
    current = _current_model_values(local=local, shared=shared)
    return {name: _config_settings.engine_order_models(name, current) for name in _config_settings.ENGINE_ORDERS}


def _saved_public_value(key: str, local: dict[str, str], shared: dict[str, str], shared_sync: bool) -> str:
    default = _config_settings.MUTABLE_KEY_DEFAULTS[key]
    stored = (
        shared.get(key, local.get(key, default))
        if shared_sync and key in _config_settings.SHARED_SETTING_KEYS
        else local.get(key, default)
    )
    return env_values.public(key, stored)


def _setting_sources() -> tuple[dict[str, str], pathlib.Path | None, dict[str, str], bool]:
    local = _config_settings.local_setting_strings(_config_settings.load_config_strict())
    shared_path = _config_settings.shared_settings_path(fetch_if_stale=True)
    shared = _config_settings.load_shared_settings(shared_path) if shared_path is not None else {}
    shared_sync = shared_path is not None and _config_settings.shared_storage_path() is not None
    return local, shared_path, shared, shared_sync


def saved_setting_value(key: str) -> str:
    local, _, shared, shared_sync = _setting_sources()
    return _saved_public_value(key, local, shared, shared_sync)


def settings_snapshot(home: pathlib.Path) -> dict[str, Any]:
    local, shared_path, shared, shared_sync = _setting_sources()
    temporary = usage_settings.temporary_settings()
    settings = {}
    for key, default in _config_settings.MUTABLE_KEY_DEFAULTS.items():
        shared_key = shared_sync and key in _config_settings.SHARED_SETTING_KEYS
        failure = None
        try:
            effective = resolve_mutable_setting(key, local=local, shared=shared, temporary=temporary)
        except ValueError as error:
            effective = None
            failure = f"{key}の設定値を読めない: {error}"
            if isinstance(error, _next_action.ActionableError):
                failure += f"。次の操作: {error.next_action}"
        source = _mutable_source(key, local, shared, temporary)
        description = _config_settings.setting_description(key)
        settings[key] = {
            "effective": env_values.public(key, effective) if isinstance(effective, str) else effective,
            **({"error": failure} if failure else {}),
            "saved": _saved_public_value(key, local, shared, shared_sync),
            "default": default,
            "source": source,
            **(
                {"pinned": key in local or (key in _config_settings.SHARED_SETTING_KEYS and key in shared)}
                if follows_default(key)
                else {}
            ),
            "shared": shared_key,
            "shared_sync": shared_key and shared_sync,
            "description": description,
            **(
                {
                    "environment": True,
                    "storage": str(config_env.path()),
                }
                if key in env_values.SETTING_FILES
                else {}
            ),
            "format": _config_settings.setting_format(key),
            "choices": _config_settings.SETTING_CHOICES.get(key),
            "array": key in _config_settings.ARRAY_KEYS,
            "temporary": config_usage.allowed_temporary_key(key),
            "host_reason": _config_settings.HOST_SETTING_REASONS.get(key),
            **({"account_setting": True} if key in _config_settings.ACCOUNT_SETTING_ENGINE else {}),
        }
    usage = usage_observation.snapshot(include_history=True)
    state = usage_settings.read_settings()
    windows = config_usage.profile_windows(usage)
    repositories = settings["repositories"]["effective"]
    return {
        "settings": settings,
        "shared_identity": _shared_settings_identity(shared_path) if shared_path is not None and shared_sync else None,
        "paths": _setting_paths(home),
        "engine_orders": resolved_engine_orders(local=local, shared=shared),
        "temporary": {"values": temporary, "until": state.get("until")},
        "repositories": json.loads(repositories) if isinstance(repositories, str) else {},
        "repository_scopes": _repository_scopes(),
        "migration_notices": config_local_migration.notices(),
        "payg_budget": {
            engine: payg_budget_status(engine, include_usage_when_disabled=True, include_peers=False).to_json()
            for engine in ("claude", "codex")
        },
        "provider_warnings": codex_provider_check.provider_warnings(
            {
                key: value
                for key in sorted(_config_settings.PROVIDER_KEYS)
                if isinstance(value := settings[key]["effective"], str)
            },
            runtime_environment.environment(),
        ),
        "model_candidates": {
            engine: sorted(name for name in catalog if engine != "codex" or name not in codex_models.FAMILIES)
            for engine in _MODEL_CATALOGS
            if (catalog := model_catalog.cached(engine)) is not None
        },
        "model_candidate_engines": tuple(_MODEL_CATALOGS),
        "usage": config_usage.cli_windows(windows),
        "can_observe_usage": True,
        "reset_editor": config_usage.reset_editor_snapshot(windows, usage["history"], state),
        "usage_display": config_usage.usage_display_snapshot(usage, state),
        "model_order_policy": config_usage.MODEL_ORDER_POLICY,
    }


def operation_text(payload: dict[str, Any], name: str, *, optional: bool = False) -> str | None:
    value = payload.get(name)
    if optional and value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name}は文字列で指定してください")
    return value


def _update_account_setting_from_screen(payload: dict[str, Any]) -> None:
    engine = operation_text(payload, "engine")
    key = operation_text(payload, "key")
    value = operation_text(payload, "value", optional=True)
    if engine not in _config_settings.ACCOUNT_SETTING_KEYS or key not in _config_settings.ACCOUNT_SETTING_KEYS[engine]:
        raise ValueError("アカウントごとに値を持てる設定を指定してください")
    identifier = current_account(engine)
    if identifier is None:
        raise ValueError(f"このホストの{engine}のアカウントを確認できません。利用枠を再取得してから操作してください")
    if payload.get("account_key") != config_usage.account_display_key(engine):
        raise ValueError(
            f"このホストの{engine}のアカウントが画面の表示から変わりました。利用枠を再取得してから操作してください"
        )
    config_accounts.update_account_setting(identifier, key, value)


def update_settings(payload: dict[str, Any]) -> None:
    action = payload.get("action")
    if action == "temporary-clear":
        config_usage.update_temporary(None, None, None)
        return
    if action == "engine-order":
        name = operation_text(payload, "engine_order")
        if name not in _config_settings.ENGINE_ORDERS:
            raise ValueError("登録済みのエンジン順を選んでください")
        save_mutable_settings(_config_settings.engine_order_models(name, _current_model_values(strict=True)))
        return
    if action == "account-setting":
        _update_account_setting_from_screen(payload)
        return
    if action == "repo":
        operation = operation_text(payload, "operation")
        repo = operation_text(payload, "repo")
        if operation not in ("add", "set", "remove") or not repo:
            raise ValueError("登録操作とリポジトリを指定してください")
        fields = ("edit", "path", "platforms", "branches", "default_branch", "merge_from", "short_name")
        values = {name: operation_text(payload, name, optional=True) for name in fields}
        values["github_issue_trusted_authors"] = operation_text(payload, "github_issue_trusted_authors", optional=True)
        github_issues = payload.get("github_issues")
        if github_issues is not None and not isinstance(github_issues, bool):
            raise ValueError("GitHubのIssueとPRを取り込むかどうかを指定してください")
        process_loop = payload.get("process_loop")
        if process_loop is not None and not isinstance(process_loop, bool):
            raise ValueError("process-loopの対象かどうかを指定してください")
        if operation == "add" and not values["edit"]:
            raise ValueError("編集可否を指定してください")
        config_repositories_cli.update_repositories(
            argparse.Namespace(
                repos_subcommand=operation, repo=repo, process_loop=process_loop, github_issues=github_issues, **values
            ),
            settings_form=True,
        )
        return
    if action == "clear":
        _clear_setting_from_screen(payload)
        return
    key, value = operation_text(payload, "key"), operation_text(payload, "value")
    if key is None or value is None or key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise ValueError("変更可能な設定を選んでください")
    if action == "set":
        confirm_saved = payload.get("confirm_saved", False)
        if not isinstance(confirm_saved, bool) or (confirm_saved and key not in _config_settings.PAYG_BUDGET_KEYS):
            raise ValueError("保存値だけを確認できる設定は従量課金の週予算です")
        normalized = _config_settings.normalize_setting(key, value)
        save_mutable_settings({key: value})
        if confirm_saved:
            if saved_setting_value(key) != normalized:
                raise ValueError(f"{key}の保存値を確認できません")
        else:
            _verify_saved_setting(key, normalized)
    elif action == "temporary":
        config_usage.update_temporary(key, value, operation_text(payload, "until", optional=True))
    elif action in ("array-add", "array-remove") and key in _config_settings.ARRAY_KEYS:
        updated = array_setting_update(key, value, remove=action == "array-remove")
        if updated is not None:
            save_mutable_settings({key: updated})
    else:
        raise ValueError("設定の操作が不正です")


def _clear_setting_from_screen(payload: dict[str, Any]) -> None:
    key = operation_text(payload, "key")
    if key is None or key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise ValueError("変更可能な設定を選んでください")
    clear_mutable_setting(key)
    _verify_saved_setting(key, _default_value(key))


def _default_value(key: str) -> str:
    return _config_settings.normalize_setting(key, _config_settings.mutable_setting_default(key))


def _cmd_config_clear(args: argparse.Namespace) -> None:
    if args.value is not None:
        raise ValueError("`--clear`では値を指定しない")
    if args.key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise _next_action.ActionableError(
            f"変更できない設定キーを指定した: {args.key}",
            next_action=f"変更可能なキーから選び直す: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}",
        )
    changed = clear_mutable_setting(args.key)
    default = _default_value(args.key)
    _verify_saved_setting(args.key, default)
    shown = env_values.public(args.key, default) or "空文字列"
    result = "設定を既定値へ戻した" if changed else "保存値は無く、既に既定値に従っている"
    _outcome.report_success(f"{result}: {args.key}（既定値: {shown}）")


def _cmd_config_get_account(args: argparse.Namespace) -> None:
    for key in cast(list[str], args.key):
        print(resolve_mutable_setting(key, account=config_accounts.account_target(args.account, key)))


def _cmd_config_set_account(args: argparse.Namespace) -> None:
    if args.key not in _config_settings.ACCOUNT_SETTING_ENGINE:
        raise ValueError(f"アカウントごとに値を持てないキーである: {args.key}")
    if args.clear == (args.value is not None):
        raise ValueError("`--account`では値を指定するか`--clear`を指定する（どちらか一方）")
    account = config_accounts.account_target(args.account, args.key)
    config_accounts.update_account_setting(account, args.key, None if args.clear else args.value)
    if not args.clear:
        _verify_saved_setting(args.key, _config_settings.normalize_setting(args.key, args.value), account=account)
    shown = "を消した" if args.clear else f"={args.value}"
    _outcome.report_success(f"アカウント{account}の設定を更新した: {args.key}{shown}")


def _cmd_config_get(args: argparse.Namespace, home: pathlib.Path) -> None:
    if getattr(args, "account", None) is not None:
        try:
            _cmd_config_get_account(args)
        except ValueError as error:
            _outcome.report_failure(str(error), next_action="対象のキーとアカウントの指定を直して再実行する")
            sys.exit(2)
        return
    requested_keys = cast(list[str], args.key)
    settings = resolved_settings(home)
    unknown_keys = [key for key in requested_keys if key not in settings]
    if unknown_keys:
        _outcome.report_failure(
            f"未知の設定キーを指定した: {', '.join(unknown_keys)}",
            next_action=f"利用可能なキーから選び直す: {', '.join(settings)}",
        )
        sys.exit(2)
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
        _outcome.report_failure("設定する値が無い", next_action=f"`atk config set {args.key} <VALUE>`で値を指定する")
        sys.exit(2)
    if args.key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        _outcome.report_failure(
            f"変更できない設定キーを指定した: {args.key}",
            next_action=f"変更可能なキーから選び直す: {', '.join(_config_settings.MUTABLE_KEY_DEFAULTS)}",
        )
        sys.exit(2)
    if args.key in _config_settings.ACCOUNT_SETTING_ENGINE:
        _outcome.report_failure(
            f"{args.key}はアカウントごとの設定であり、端末の値としては保存できない",
            next_action=account_setting_guidance(args.key),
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
    _report_candidate_warnings(_stage_model_candidate_warnings(args.key, args.value))
    value = _config_settings.normalize_setting(args.key, args.value)
    save_mutable_settings({args.key: value})
    _verify_saved_setting(args.key, value)
    following = ""
    if follows_default(args.key) and value == _default_value(args.key):
        following = "（既定値と同じため保存せず、既定値に従う）"
    _outcome.report_success(f"設定を更新した: {args.key}={env_values.public(args.key, value)}{following}")


def _verify_saved_setting(key: str, value: str, *, account: str | None = None) -> None:
    effective = resolve_mutable_setting(key, account=account)
    if key in env_values.SETTING_FILES:
        saved = _config_settings.local_setting_strings(_config_settings.load_config_strict()).get(key, "")
        expected = env_values.restore(key, value, saved)
        if env_values.parse(effective) == env_values.parse(expected):
            return
    if effective == value:
        return
    local = _config_settings.load_config()
    path = _config_settings.shared_settings_path()
    shared = _config_settings.load_shared_settings(path) if path is not None else {}
    source = _mutable_source(key, local, shared, usage_settings.temporary_settings())
    if source == "一時指定":
        next_action = f"atk config temporary clear {key}で一時指定を解除して、atk config get {key}で確かめる"
    elif source.startswith(_config_settings.CONFIG_ENV_PREFIX):
        next_action = f"環境変数{source}を解除し、atk config get {key}で確かめる"
    else:
        next_action = f"atk config snapshotで設定元を確認し、atk config get {key}で現在値を確かめる"
    raise _next_action.ActionableError(
        f"{key}の指定値は保存済みだが、実効値は別の設定を優先している: {source}", next_action=next_action
    )


def _mutable_source(key: str, local: dict[str, Any], shared: dict[str, str], temporary: dict[str, str]) -> str:
    if key in _config_settings.SAVED_ONLY_KEYS:
        return mutable_setting_source(key, environment_source="", temporary={}, local=local, shared=shared)
    env = _config_settings.config_env_name(key)
    source = env if runtime_environment.environment().get(env) else ""
    return mutable_setting_source(key, environment_source=source, temporary=temporary, local=local, shared=shared)


def _cmd_config_engine_order(args: argparse.Namespace) -> None:
    if args.engine_order in (None, _config_settings.ENGINE_ORDER_SHOW):
        for name, order_settings in resolved_engine_orders().items():
            print(f"{name}:")
            for key, value in order_settings.items():
                print(f"  {key}: {value}")
        return
    settings = _config_settings.engine_order_models(args.engine_order, _current_model_values(strict=True))
    save_mutable_settings(settings)
    _outcome.report_success(f"工程別モデル設定のエンジン順を「{args.engine_order}」へ切り替えて保存した: {len(settings)}件")
    for key, value in settings.items():
        print(f"{key}: {value}")


def _parse_stage_model(value: str) -> tuple[str, str, str | None]:
    engine, _, rest = value.partition(":")
    if engine == "opencode":
        model, explicit, effort = rest.rpartition("@")
        if explicit:
            return engine, model, effort
        return engine, rest, None
    model, effort_sep, effort = rest.partition("/")
    return engine, model, effort if effort_sep else None


def parse_stage_model_candidates(value: str) -> list[tuple[str, str, str]]:
    _config_settings.validate_stage_model_candidates(value)
    return [
        (engine, model, effort or "medium")
        for engine, model, effort in (_parse_stage_model(candidate) for candidate in value.split(","))
    ]


def parse_unresolved_model_candidates(model_type: str) -> list[tuple[str, str, str]]:
    if model_type in _config_settings.MODEL_TYPES:
        key = f"{model_type}_model"
        value = resolve_mutable_setting(key)
        return parse_stage_model_candidates(value)
    try:
        return parse_stage_model_candidates(model_type)
    except ValueError as error:
        available = list(_config_settings.MODEL_TYPES)
        raise ValueError(
            f"unknown model_type: {model_type} "
            f"(available: {', '.join(available)}; or pass candidates like codex:gpt-6-sol/medium)"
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
    "アカウントごとの値を読み書きする。`<claude|codex>:<識別子>`か、そのキーのengineで直近に観測したアカウントを指す`current`。"
    "対象キー: " + "、".join(_config_settings.ACCOUNT_SETTING_ENGINE)
)


def build_parser(config: argparse.ArgumentParser) -> None:
    sub = _atk_help.add_subcommands(config, dest="config_subcommand", required=False)
    config_usage.build_parser(sub)
    _atk_help.add_command(sub, "show", **_atk_help.HELP["atk config show"])
    _atk_help.add_command(sub, "list", **_atk_help.HELP["atk config list"])
    for name in ("snapshot", "update"):
        parser = _atk_help.add_command(sub, name, **_atk_help.HELP[f"atk config {name}"])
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
    set_.add_argument("value", metavar="VALUE", nargs="?", help="設定する値。モデルの複数候補はASCIIカンマ区切りで指定する。")
    set_.add_argument("--account", metavar="ACCOUNT", help=_ACCOUNT_HELP)
    set_.add_argument(
        "--clear",
        action="store_true",
        help="KEYの保存値（共有設定を含む）を消し、既定値へ戻す。`--account`と組むとその行からKEYの値を消す。",
    )
    engine_order = _atk_help.add_command(sub, "engine-order", **_atk_help.HELP["atk config engine-order"])
    engine_order.add_argument(
        "engine_order",
        metavar="NAME",
        nargs="?",
        choices=(_config_settings.ENGINE_ORDER_SHOW, *_config_settings.ENGINE_ORDERS),
        help=f"適用するエンジン順の名前。`{_config_settings.ENGINE_ORDER_SHOW}`または省略で全てのエンジン順の値を保存せずに表示する。",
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
        if sub in {"usage", "temporary"}:
            config_usage.dispatch(args, resolve=resolve_mutable_setting, refresh=refresh)
        elif sub in {"show", "list"}:
            return _cmd_config_show(home)
        elif sub == "snapshot":
            read_only = getattr(args, "read_only", False)
            if getattr(args, "observe_model_catalog", False):
                if not read_only:
                    raise ValueError("--observe-model-catalogには--read-onlyが必要です")
                refresh_model_catalogs()
            if getattr(args, "observe_usage", False):
                if not read_only:
                    raise ValueError("--observe-usageには--read-onlyが必要です")
                if observe_usage is not None:
                    observe_usage()
            print(json.dumps(settings_snapshot(home)))
        elif sub == "update":
            payload = json.load(sys.stdin.buffer)
            if not isinstance(payload, dict):
                raise ValueError("標準入力に設定操作のJSONオブジェクトを指定してください")
            update_settings(payload)
            _outcome.report_success("設定操作を適用した")
        elif sub == "get":
            _cmd_config_get(args, home)
        elif sub == "engine-order":
            _cmd_config_engine_order(args)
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
        _outcome.report_failure(str(error), next_action=next_action)
        return 2
    return 0


def array_setting_update(key: str, item: str, *, remove: bool) -> str | None:
    if key not in _config_settings.ARRAY_KEYS:
        raise ValueError(f"{key}は配列型の設定ではない。単一値の設定には`atk config set`を使う")
    stored = _config_settings.load_config_strict()
    value = stored.get(key, _config_settings.mutable_setting_default(key))
    if not isinstance(value, str):
        raise ValueError(f"{key}の保存値はJSON文字列配列を表す文字列で指定する")
    items = list(_config_settings.parse_remote_hosts(value))
    _config_settings.validate_mutable_setting(key, json.dumps([item]))
    if remove:
        if item not in items:
            raise ValueError(f"要素が存在しない: {item}。現在の一覧: {json.dumps(items, ensure_ascii=False)}")
        items = [current for current in items if current != item]
    elif item in items:
        return None
    else:
        items.append(item)
    return json.dumps(items, ensure_ascii=False)


def _cmd_config_array(args: argparse.Namespace, *, remove: bool) -> None:
    value = array_setting_update(args.key, args.value, remove=remove)
    if value is None:
        _outcome.report_success(f"既に登録されているため変更しない: {args.value}")
    else:
        _cmd_config_set(argparse.Namespace(key=args.key, value=value))

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
from typing import Any, NotRequired, TypedDict

from agent_toolkit._atk import (
    config_approvals,
    config_defaults,
    config_descriptions,
    config_env,
    config_keys,
    config_repositories_cli,
    config_stage_models,
    config_usage,
    config_usage_view,
    config_verify,
    secret_values,
)
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk.config_resolution import current_account, payg_budget_status, resolve_mutable_setting
from agent_toolkit._common import (
    env_values,
    model_catalog,
    payg_budget,
    payg_spending,
    runtime_environment,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import auth_store, codex_provider_check, config_accounts, config_local_migration, publisher
lazy from agent_toolkit._atk import config as _config
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._git import remote as git_remote


def _saved_public_value(key: str, local: dict[str, str], shared: dict[str, str], shared_sync: bool) -> str:
    default = _config_settings.MUTABLE_KEY_DEFAULTS[key]
    if key in _config_settings.PAYG_BUDGET_KEYS:
        budget = _config_settings.payg_account_budget(key, local=local, shared=shared)[1]
        return local.get(key, default) if budget is None else budget
    stored = (
        shared.get(key, local.get(key, default))
        if shared_sync and key in _config_settings.SHARED_SETTING_KEYS
        else local.get(key, default)
    )
    return env_values.public(key, stored)


def _setting_sources() -> tuple[dict[str, str], pathlib.Path | None, dict[str, str], bool]:
    local = _config_settings.editable_local_settings(_config_settings.load_config_strict())
    shared_path = _config_settings.shared_settings_path(fetch_if_stale=True)
    shared = _config_settings.load_shared_settings(shared_path, defer_accounts=True) if shared_path is not None else {}
    shared_sync = shared_path is not None and _config_settings.shared_storage_path() is not None
    return local, shared_path, shared, shared_sync


def saved_setting_value(key: str) -> str:
    local, _, shared, shared_sync = _setting_sources()
    return _saved_public_value(key, local, shared, shared_sync)


def temporary_key_available(key: str) -> bool:
    return key != "codex_fast_mode" and config_usage.allowed_temporary_key(key)


def _payg_display(engine: str) -> payg_budget.BudgetSnapshot:
    status = payg_budget_status(engine, include_usage_when_disabled=True, include_peers=False)
    try:
        key_configured = bool(resolve_mutable_setting("gemini_payg_api_key"))
    except OSError, ValueError:
        key_configured = False
    display = status.to_json()
    display.pop("reason", None)
    return {**display, **payg_budget.display_fields(status, key_configured=key_configured)}


class _AccountRow(TypedDict):
    key: str
    saved: bool


class _Setting(TypedDict):
    group: str
    effective: str | None
    error: NotRequired[str]
    read_only: NotRequired[bool]
    saved: str
    default: str
    source: str
    pinned: NotRequired[bool]
    shared: bool
    description: str
    environment: NotRequired[bool]
    storage: NotRequired[str]
    format: str
    choices: tuple[str, ...] | None
    secret: NotRequired[bool]
    multiline: NotRequired[bool]
    array: bool
    temporary: bool
    host_reason: str | None
    account_setting: NotRequired[bool]
    account_row: NotRequired[_AccountRow]
    stage: NotRequired[config_usage.StageView]


class _AccountRowFields(TypedDict, total=False):
    account_row: _AccountRow


class _Temporary(TypedDict):
    values: dict[str, str]
    until: object
    claude_weekly_reserve_until: object
    individual: bool
    checked_updates: bool
    errors: NotRequired[dict[str, str]]


class SettingsSnapshot(TypedDict):
    settings: dict[str, _Setting]
    model_catalogs: dict[str, model_catalog.Catalog | None]
    shared_identity: str | None
    paths: dict[str, str]
    temporary: _Temporary
    repositories: object
    repository_scopes: dict[str, str]
    publishers: NotRequired[dict[str, str]]
    publisher_here: NotRequired[str]
    protected: secret_values.Screen
    migration_notices: list[dict[str, str]]
    payg_protocol: int
    payg_reserved: dict[str, float]
    payg_budget: dict[str, payg_budget.BudgetSnapshot]
    provider_warnings: list[dict[str, str]]
    usage: list[dict[str, Any]]
    can_observe_usage: bool
    serve_passkeys: auth_store.PasskeyList
    reset_editor: config_usage.ResetEditor
    codex_account: str | None
    usage_display: config_usage.UsageDisplay


def settings_snapshot(home: pathlib.Path) -> SettingsSnapshot:
    local, shared_path, shared, shared_sync = _setting_sources()
    state = config_usage_view.editable_state(usage_settings.read_settings())
    temporary, deadline_errors = config_usage_view.temporary_for_edit(state)
    temporary_until, reserve_until = usage_settings.temporary_deadlines(state)
    settings: dict[str, _Setting] = {}
    for key, default in _config_settings.MUTABLE_KEY_DEFAULTS.items():
        shared_key = shared_sync and key in _config_settings.SHARED_SETTING_KEYS
        failure = None
        account_row: _AccountRowFields = {}
        source = "不明"
        saved = ""
        try:
            saved = _saved_public_value(key, local, shared, shared_sync)
            account_row = _account_row(key, local, shared)
            source = config_verify.mutable_source(key, local, shared, temporary)
            if source == "一時指定" and "until" in deadline_errors:
                raise ValueError(deadline_errors["until"])
            if isinstance(saved, _config_settings.InvalidText):
                raise ValueError(saved)
            effective = resolve_mutable_setting(key, local=local, shared=shared, temporary=temporary)
        except ValueError as error:
            effective = None
            repair = key in _config_settings.PAYG_BUDGET_KEYS | _config_settings.PAYG_ACCOUNT_KEYS | {"account_settings"}
            if (
                repair
                and not source.startswith(_config_settings.CONFIG_ENV_PREFIX)
                and isinstance(error, _next_action.ActionableError)
                and isinstance(error.__cause__, ValueError)
            ):
                cause = error.__cause__
            else:
                cause = error
            reason = str(cause).removesuffix(f"\n{Check.MISTAKE}")
            if isinstance(temporary.get(key) if source == "一時指定" else saved, _config_settings.InvalidText):
                reason = "値を文字列で入力し直してください"
            failure = f"{key}の設定値を読めない: {reason}"
            if source == "一時指定":
                failure = f"{key}の一時指定を読めない: {reason.rstrip('。')}。"
            elif source == "不明":
                engine = _config_settings.BUDGET_ENGINES[key]
                failure += f"。{payg_budget.account_setting_key(engine)}とaccount_settingsを確認してください。"
            elif isinstance(error, _next_action.ActionableError) and (
                source.startswith(_config_settings.CONFIG_ENV_PREFIX)
                or key not in _config_settings.PAYG_BUDGET_KEYS | {"account_settings"}
            ):
                failure += f"。次の操作: {error.next_action}"
        description = config_descriptions.setting_description(key)
        settings[key] = {
            "group": config_keys.SETTING_GROUP[key],
            "effective": env_values.public(key, effective) if isinstance(effective, str) else effective,
            **({"error": failure} if failure else {}),
            **({"read_only": True} if source == "不明" else {}),
            "saved": saved,
            "default": default,
            "source": source,
            **({"pinned": _pinned(key, local, shared)} if config_defaults.follows_default(key) else {}),
            "shared": shared_key,
            "description": description,
            **(
                {
                    "environment": True,
                    "storage": str(config_env.path()),
                }
                if key in env_values.SECRET_LINE_KEYS
                else {}
            ),
            "format": config_descriptions.setting_format(key),
            "choices": _config_settings.SETTING_CHOICES.get(key),
            **({"secret": True} if key in env_values.GEMINI_KEYS else {}),
            **({"multiline": True} if key == env_values.PROTECTED_ENV_NAMES else {}),
            "array": key in _config_settings.ARRAY_KEYS,
            "temporary": temporary_key_available(key),
            "host_reason": _config_settings.HOST_SETTING_REASONS.get(key),
            **({"account_setting": True} if key in _config_settings.ACCOUNT_SETTING_ENGINE else {}),
            **account_row,
        }
    for row in config_usage.stage_models_view(admissions=False):
        settings[f"{row['stage']}_models"]["stage"] = row
    budgets = {}
    for engine in payg_budget.ENGINES:
        item = settings[payg_budget.budget_setting_key(engine)]
        if item["effective"] is None or settings[payg_budget.account_setting_key(engine)]["effective"] is None:
            continue
        try:
            budgets[engine] = _payg_display(engine)
        except ValueError as error:
            item["error"] = f"{engine}の週予算を読めない: {error}"
    usage = usage_observation.snapshot(include_history="claude_usage")
    windows = config_usage.profile_windows(usage)
    raw_repositories = settings["repositories"]["effective"]
    repositories = json.loads(raw_repositories) if isinstance(raw_repositories, str) else {}
    publishers = {}
    for repo in repositories:
        try:
            owner = publisher.get_publisher(repo)
        except OSError, ValueError:
            publishers[repo] = "取得できません"
        else:
            if owner:
                publishers[repo] = str(owner)
    return {
        "settings": settings,
        "model_catalogs": {engine: model_catalog.cached(engine) for engine in config_stage_models.MODEL_CATALOGS},
        "shared_identity": _shared_settings_identity(shared_path) if shared_path is not None and shared_sync else None,
        "paths": _config.setting_paths(home),
        "temporary": {
            "values": temporary,
            "until": temporary_until,
            "claude_weekly_reserve_until": reserve_until,
            "individual": True,
            "checked_updates": True,
            **({"errors": deadline_errors} if deadline_errors else {}),
        },
        "repositories": repositories,
        "publishers": publishers,
        "publisher_here": str(publisher.here()),
        "repository_scopes": _repository_scopes(),
        "protected": secret_values.screen(secret_values.collect()),
        "migration_notices": config_local_migration.notices(),
        "payg_protocol": payg_budget.WALLET_PROTOCOL,
        "payg_reserved": {engine: payg_spending.default().reserved_usd(engine) for engine in payg_budget.ENGINES},
        "payg_budget": budgets,
        "provider_warnings": codex_provider_check.provider_warnings(
            {
                key: value
                for key in sorted(_config_settings.PROVIDER_KEYS)
                if isinstance(value := settings[key]["effective"], str)
            },
            runtime_environment.environment(),
        ),
        "usage": config_usage.cli_windows(windows),
        "can_observe_usage": True,
        "serve_passkeys": auth_store.passkey_list(),
        "reset_editor": config_usage.reset_editor_snapshot(windows, usage["history"], state),
        "codex_account": current_account("codex"),
        "usage_display": config_usage.usage_display_snapshot(
            usage,
            state,
            include_accounts=not any(
                "error" in settings[key] for key in ("account_settings", *_config_settings.ACCOUNT_SETTING_ENGINE)
            ),
        ),
    }


def _pinned(key: str, local: dict[str, str], shared: dict[str, str]) -> bool:
    saved = shared.get(key, local.get(key)) if key in _config_settings.SHARED_SETTING_KEYS else local.get(key)
    if saved is not None and key in _config_settings.SHARED_COPY.keys:
        return not config_defaults.is_default_value(key, saved)
    return saved is not None


def _account_row(key: str, local: dict[str, str], shared: dict[str, str]) -> _AccountRowFields:
    row, budget = _config_settings.payg_account_budget(key, local=local, shared=shared)
    return {"account_row": {"key": row, "saved": budget is not None}} if row else {}


TEMPORARY_ACTIONS = ("temporary", "temporary-value", "temporary-remove", "temporary-clear")
RELOAD_ACTION = "画面を再読み込みし、もう一度保存する"


def _malformed(reason: str) -> _next_action.ActionableError:
    return _next_action.ActionableError(reason, next_action=RELOAD_ACTION)


def operation_text(payload: dict[str, Any], name: str, *, optional: bool = False) -> str | None:
    value = payload.get(name)
    if optional and value is None:
        return None
    if not isinstance(value, str):
        raise _malformed(f"{name}は文字列で指定してください")
    return value


def settings_operation(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(Check.MISTAKE.explain("標準入力に設定操作のJSONオブジェクトを指定してください"))
    return payload


def _account_setting_target(payload: dict[str, Any]) -> tuple[str, str, str | None]:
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
    if value is not None:
        _config_settings.validate_mutable_setting(key, value)
    return identifier, key, value


def _mutable_key(payload: dict[str, Any]) -> str:
    key = operation_text(payload, "key")
    if key is None or key not in _config_settings.MUTABLE_KEY_DEFAULTS:
        raise ValueError("変更可能な設定を選んでください")
    return key


def validate_update(payload: dict[str, Any]) -> None:
    action = payload.get("action")
    if action in ("repo", "temporary-clear"):
        return
    if action == "temporary-remove":
        key = operation_text(payload, "key")
        if not key:
            raise ValueError("解除する一時指定を選んでください")
        config_usage.validate_temporary(key, None, None)
        return
    if action == "account-setting":
        _account_setting_target(payload)
        return
    if action == "clear":
        _config.check_clearable(_mutable_key(payload))
        return
    if action not in ("set", "temporary-value", "temporary", "array-add", "array-remove"):
        raise _malformed("設定の操作が不正です")
    key, value = _mutable_key(payload), operation_text(payload, "value")
    if action == "set":
        confirm_saved = payload.get("confirm_saved", False)
        if not isinstance(confirm_saved, bool) or (confirm_saved and key not in _config_settings.PAYG_BUDGET_KEYS):
            raise _malformed("保存値だけを確認できる設定は従量課金の週予算です")
        _config_settings.validate_mutable_setting(key, value or "")
    elif action == "temporary-value":
        config_usage.validate_temporary(key, value, None, settings_form=True)
    elif action == "temporary":
        config_usage.validate_temporary(key, value, operation_text(payload, "until", optional=True), settings_form=True)
    elif key not in _config_settings.ARRAY_KEYS:
        raise _malformed("設定の操作が不正です")


class SettingConflict(_next_action.ActionableError):
    pass


def check_expected(expected: object, latest: object) -> None:
    if isinstance(expected, str) and latest is not None and latest != expected:
        raise SettingConflict(
            f"保存値が他で変更されました。最新の保存値: {latest or '未指定'}",
            next_action="最新の値を確かめ、入力した値で上書きするならもう一度保存する",
        )


def temporary_conflict_action(action: str) -> str:
    if action in ("temporary-remove", "temporary-clear"):
        return "最新の内容を確かめ、必要ならもう一度解除する"
    return "最新の内容を確かめ、もう一度保存する"


def _update_temporary(payload: dict[str, Any], approved_budgets: config_approvals.BudgetApproval | None) -> None:
    action = payload["action"]
    key = None if action == "temporary-clear" else operation_text(payload, "key")
    value = operation_text(payload, "value") if action in ("temporary", "temporary-value") else None
    expected = operation_text(payload, "expected", optional=True)
    next_action = temporary_conflict_action(action)

    def check_current(values: dict[str, str], until: object, reserve_until: object) -> None:
        changes = []
        if "expected_until" in payload and until != payload["expected_until"]:
            changes.append(f"最新の期限: {until or 'なし'}。一時指定の期限がほかで変更されました")
        if "expected_reserve_until" in payload and reserve_until != payload["expected_reserve_until"]:
            changes.append(f"利用枠の保護の期限がほかで変更されました。最新の期限: {reserve_until or 'なし'}")
        # 新規追加はnullで未指定を照合し、照合を求めない呼び出しはexpectedを省く。 pyfltr: allow-comment(判断の理由)
        if key is not None and "expected" in payload and values.get(key) != expected:
            current = values.get(key)
            changed = "解除されました" if current is None else "変更されました"
            latest = "" if current is None else f"最新の値: {current}。"
            changes.insert(0, f"{latest}{key}の一時指定が、ほかで{changed}")
        elif "expected_values" in payload and values != payload["expected_values"]:
            changes.append("一時指定の項目か値がほかで変更されました")
        if changes:
            raise SettingConflict("。".join(changes), next_action=next_action)

    config_usage.update_temporary(
        key,
        value,
        operation_text(payload, "until", optional=True) if action == "temporary" else None,
        keep_until=action == "temporary-value",
        approved_budgets=approved_budgets,
        settings_form=True,
        check_current=check_current,
    )


def update_settings(payload: dict[str, Any], *, approved_budgets: config_approvals.BudgetApproval | None = None) -> None:
    validate_update(payload)
    action = payload.get("action")
    if action in TEMPORARY_ACTIONS:
        _update_temporary(payload, approved_budgets)
        return
    if action == "account-setting":
        config_accounts.update_account_setting(*_account_setting_target(payload))
        return
    if action == "repo":
        operation = operation_text(payload, "operation")
        repo = operation_text(payload, "repo")
        if operation == "publisher" and repo:
            value = operation_text(payload, "publisher")
            if not value:
                raise ValueError("publisherにはhereかユーザー@ホストを指定してください")
            publisher.set_publisher(repo, value, user_instruction=payload.get("user_instruction") is True)
            return
        if operation not in ("add", "set", "remove") or not repo:
            raise _malformed("登録操作とリポジトリを指定してください")
        fields = ("edit", "path", "platforms", "branches", "default_branch", "merge_from", "short_name")
        values = {name: operation_text(payload, name, optional=True) for name in fields}
        values["github_issue_trusted_authors"] = operation_text(payload, "github_issue_trusted_authors", optional=True)
        github_issues = payload.get("github_issues")
        if github_issues is not None and not isinstance(github_issues, bool):
            raise _malformed("GitHubのIssueとPRを取り込むかどうかを指定してください")
        process_loop = payload.get("process_loop")
        if process_loop is not None and not isinstance(process_loop, bool):
            raise _malformed("process-loopの対象かどうかを指定してください")
        if operation == "add" and not values["edit"]:
            raise ValueError("編集可否を指定してください")
        config_repositories_cli.update_repositories(
            argparse.Namespace(
                repos_subcommand=operation, repo=repo, process_loop=process_loop, github_issues=github_issues, **values
            ),
            settings_form=True,
        )
        return
    key = _mutable_key(payload)
    if action == "clear":
        _config.clear_mutable_setting(key)
        config_verify.verify_saved_setting(key, config_defaults.default_value(key))
        return
    value = operation_text(payload, "value") or ""
    if action == "set":
        normalized = _config_settings.normalize_setting(key, value)
        if key == "account_settings":
            expected = operation_text(payload, "expected", optional=True)
            if expected is None:
                expected = saved_setting_value(key)

            def replace_table(current: str) -> str:
                check_expected(expected, current)
                return normalized

            config_accounts.update_table(replace_table, repair=True)
        else:
            _config.save_mutable_settings({key: value})
        if payload.get("confirm_saved"):
            if saved_setting_value(key) != normalized:
                raise _next_action.ActionableError(
                    f"{key}の保存値を確認できません",
                    next_action="画面を再読み込みして今の値を確かめ、違っていればもう一度保存する",
                )
        else:
            config_verify.verify_saved_setting(key, normalized)
    else:
        updated = array_setting_update(key, value, remove=action == "array-remove")
        if updated is not None:
            _config.save_mutable_settings({key: updated})


def _repository_scopes() -> dict[str, str]:
    try:
        scopes = _config_settings.repository_scopes()
    except ValueError:
        return {}
    return {repo: _config_settings.REPOSITORY_SCOPE_LABELS[scope] for repo, scope in scopes.items() if scope != "shared"}


def _shared_settings_identity(path: pathlib.Path) -> str | None:
    directory = path.parent
    try:
        branch = git_command.query(["symbolic-ref", "-q", "HEAD"], directory, absent=(1, 128))
        if not branch:
            return None
        upstream = git_command.query(
            ["for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)", branch.strip()], directory
        )
        remote, _, ref = (upstream or "").rstrip("\n").partition("\0")
        if not remote or remote == "." or not ref:
            return None
        url = git_command.query(["remote", "get-url", "--push", "--", remote], directory, absent=(2, 128))
        if not url:
            return None
        location = git_remote.parse_remote_location(url)
    except OSError, ValueError, subprocess.SubprocessError:
        return None
    if not location.hostname or location.protocol not in (None, "http", "https", "ssh"):
        return None
    default_port = {None: 22, "ssh": 22, "http": 80, "https": 443}[location.protocol]
    endpoint = None if location.port in (None, default_port) else (location.protocol, location.port)
    identity = (location.hostname.lower(), endpoint, location.project_path, ref, path.name)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def array_setting_update(key: str, item: str, *, remove: bool) -> str | None:
    if key not in _config_settings.ARRAY_KEYS:
        raise ValueError(f"{key}は配列型の設定ではない。単一値の設定には`atk config set`を使う")
    stored = _config_settings.load_config_strict()
    value = stored.get(key, _config_settings.mutable_setting_default(key))
    if not isinstance(value, str):
        raise ValueError(f"{key}の保存値はJSON文字列配列を表す文字列で指定する")
    items = list(_config_settings.parse_remote_hosts(value))
    _config_settings.validate_mutable_setting(key, json.dumps([item]), stored=remove)
    if remove:
        if item not in items:
            raise ValueError(f"要素が存在しない: {item}。現在の一覧: {json.dumps(items, ensure_ascii=False)}")
        items = [current for current in items if current != item]
    elif item in items:
        return None
    else:
        items.append(item)
    return json.dumps(items, ensure_ascii=False)

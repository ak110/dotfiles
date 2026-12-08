"""工程別モデルの候補を実行系の一覧と照らして警告し、エンジン順を表示・保存する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import subprocess

from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import config_shared_migration
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.config_resolution import resolve_mutable_setting
from agent_toolkit._common import codex_models, effort, model_catalog
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.diagnostic_redaction import redact_secrets
lazy from agent_toolkit._atk import config as _config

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


MODEL_CATALOGS = {"codex": lambda: model_catalog.get("codex", _codex_names), "agy": effort.agy_models}
_MODEL_CATALOG_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def refresh_model_catalogs() -> None:
    for load in MODEL_CATALOGS.values():
        try:
            load()
        except _MODEL_CATALOG_ERRORS:
            continue


def parse_stage_model(value: str) -> tuple[str, str, str | None]:
    engine, _, rest = value.partition(":")
    if engine == "opencode":
        model, explicit, effort = rest.rpartition("@")
        if explicit:
            return engine, model, effort
        return engine, rest, None
    model, effort_sep, effort = rest.partition("/")
    return engine, model, effort if effort_sep else None


def stage_model_candidate_warnings(key: str, value: str) -> list[tuple[str, str]]:
    warnings: list[tuple[str, str]] = []
    if key not in _config_settings.MODEL_DEFAULTS:
        return warnings
    catalogs: dict[str, model_catalog.Catalog | None] = {}
    for candidate in value.split(","):
        engine, model, level = parse_stage_model(candidate)
        if engine == "opencode":
            continue
        if engine in MODEL_CATALOGS and engine not in catalogs:
            try:
                catalogs[engine] = MODEL_CATALOGS[engine]()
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


def report_candidate_warnings(warnings: list[tuple[str, str]]) -> None:
    grouped: dict[str, list[str]] = {}
    for message, action in warnings:
        grouped.setdefault(action, []).append(message)
    for action, messages in grouped.items():
        message = ("\n" + _outcome.WARNING_PREFIX).join(messages)
        _outcome.report_warning(message, next_action=action)


def save_engine_order(name: str) -> dict[str, str]:
    """工程別モデル設定をエンジン順`name`へ並べ替えて保存し、保存した値を返す。  pyfltr: allow-comment

    並べ替えは現在の値から作るため、共有設定では同期と排他の内側で読んだ値を使い、他の端末が先に保存した値を戻さない。
    """
    path = config_shared_migration.shared_write_path()
    if path is None or not _config_settings.SHARED_SETTING_KEYS.issuperset(_config_settings.ENGINE_ORDER_KEYS):
        settings = _config_settings.engine_order_models(name, _current_model_values(strict=True))
        _config.save_mutable_settings(settings)
        return settings
    saved: dict[str, str] = {}

    def update(current: dict[str, str]) -> dict[str, str]:
        saved.clear()
        saved.update(_config_settings.engine_order_models(name, _current_model_values(shared=current, strict=True)))
        return current | saved

    config_shared_migration.update_shared_settings(path, update)
    return saved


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


def cmd_engine_order(args: argparse.Namespace) -> None:
    if args.engine_order in (None, _config_settings.ENGINE_ORDER_SHOW):
        for name, order_settings in resolved_engine_orders().items():
            print(f"{name}:")
            for key, value in order_settings.items():
                print(f"  {key}: {value}")
        return
    settings = save_engine_order(args.engine_order)
    _outcome.report_success(f"工程別モデル設定のエンジン順を「{args.engine_order}」へ切り替えて保存した: {len(settings)}件")
    for key, value in settings.items():
        print(f"{key}: {value}")

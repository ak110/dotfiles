"""工程別モデルの候補の書式を解釈し、実行系のモデル一覧を取得する。  pyfltr: allow-comment"""

from __future__ import annotations

import subprocess
from typing import Any

from agent_toolkit._common import codex_models, effort, model_catalog


def _codex_names() -> model_catalog.Catalog:
    return codex_names(codex_models.list_models())


def codex_names(items: list[dict[str, Any]]) -> model_catalog.Catalog:
    catalog = [item for item in items if not item.get("hidden")]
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


def reference(engine: str, kind: str) -> str:
    from agent_toolkit._atk import config_resolution

    if kind == "subscription":
        return ""
    key = {"agy": "gemini_{}_api_key", "codex": "codex_{}_provider", "claude": "claude_{}_env"}[engine]
    return config_resolution.resolve_mutable_setting(key.format(kind))


def connection_scope(engine: str, kind: str) -> str:
    return model_catalog.scope(engine, kind, reference(engine, kind))


def connection_catalog(engine: str, kind: str, *, fetch: bool) -> model_catalog.Catalog | None:
    if engine not in MODEL_CATALOGS:
        return None
    if kind == "subscription":
        return MODEL_CATALOGS[engine]() if fetch else model_catalog.cached(engine)
    value = reference(engine, kind)
    if not value:
        return None
    scope = model_catalog.scope(engine, kind, value)
    if not fetch:
        return model_catalog.cached(scope)
    if engine == "agy":
        return model_catalog.get(scope, lambda: effort.fetch_agy_models(value))
    from agent_toolkit._atk import codex_connection
    from agent_toolkit._common import runtime_environment

    provider = codex_connection.configured_provider(kind)
    command = ("codex", "app-server", "--stdio", *codex_connection.provider_arguments(provider))
    return model_catalog.get(
        scope, lambda: codex_names(codex_models.list_models_at(command, environment=dict(runtime_environment.environment())))
    )


def refresh_model_catalogs() -> None:
    for load in MODEL_CATALOGS.values():
        try:
            load()
        except _MODEL_CATALOG_ERRORS:
            continue
    from agent_toolkit._atk import config_resolution, usage_control

    for engine in MODEL_CATALOGS:
        for kind in ("credits", "payg"):
            try:
                if engine == "agy":
                    key = reference(engine, kind)
                    if not key or not (
                        usage_control.credits_available(key)
                        if kind == "credits"
                        else config_resolution.payg_budget_status("gemini").allowed
                    ):
                        continue
                connection_catalog(engine, kind, fetch=True)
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

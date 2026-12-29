from __future__ import annotations

import subprocess
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk import outcome
from agent_toolkit._common import codex_models, effort, model_catalog, usage_settings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._common.connection_limit import ConnectionKind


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
        return model_catalog.get(scope, lambda: effort.fetch_agy_api_key_models(value))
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
    for engine in MODEL_CATALOGS:
        for kind in ("credits", "payg"):
            try:
                if _can_fetch(engine, kind):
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


def _can_fetch(engine: str, kind: ConnectionKind) -> bool:
    if engine != "agy" or kind == "subscription":
        return True
    from agent_toolkit._atk import config_resolution, usage_materials

    key = reference(engine, kind)
    return bool(key) and (
        usage_materials.credits_available(key) if kind == "credits" else config_resolution.payg_budget_status("gemini").allowed
    )


def _catalogs(engine: str) -> Iterator[model_catalog.Catalog | None]:
    missing: list[ConnectionKind] = []
    for kind in ("subscription", "credits", "payg"):
        try:
            if kind != "subscription" and not reference(engine, kind):
                continue
            catalog = connection_catalog(engine, kind, fetch=False)
        except _MODEL_CATALOG_ERRORS:
            yield None
            continue
        if catalog:
            yield catalog
        else:
            missing.append(kind)
    for kind in missing:
        try:
            yield connection_catalog(engine, kind, fetch=True) if _can_fetch(engine, kind) else None
        except _MODEL_CATALOG_ERRORS:
            yield None


def _connection_levels(engine: str, model: str, requested: str) -> tuple[list[str], str]:
    levels = []
    unknown = ""
    for catalog in _catalogs(engine):
        if not catalog:
            unknown = "モデル一覧を取得できない接続がある"
        elif model in catalog:
            if supported := catalog[model]:
                levels.extend(supported)
                if requested in supported:
                    break
            else:
                unknown = "モデルのeffort情報がない"
    return list(dict.fromkeys(levels)), unknown


class MissingCandidatesError(ActionableError):
    code = "missing_candidates"


def missing_engines(key: object, value: object) -> list[str]:
    if key not in usage_settings.STAGE_MODEL_KEYS or key == "write_models" or not isinstance(value, str) or not value:
        return []
    return sorted({"claude", "codex"} - {candidate.partition(":")[0] for candidate in value.split(",")})


def check_new_candidates(key: str, value: str, *, temporary: bool = False) -> None:
    if key not in usage_settings.STAGE_MODEL_KEYS or not value:
        return
    candidates = value.split(",")
    if not temporary and (missing := missing_engines(key, value)):
        raise MissingCandidatesError(
            Check.MISTAKE.explain(f"{key} に{'と'.join(missing)}の候補がありません"),
            next_action="claudeとcodexを各1つ以上含めるか、空欄で期間配分の判断に任せる",
        )
    for candidate in candidates:
        engine, model, explicit = parse_stage_model(candidate)
        requested = explicit or "medium"
        unknown = ""
        if engine in MODEL_CATALOGS:
            levels, unknown = _connection_levels(engine, model, requested)
        else:
            try:
                levels = list(effort.opencode_variants(model) if engine == "opencode" else effort.cli_levels(engine, model))
            except _MODEL_CATALOG_ERRORS:
                levels = []
                unknown = "モデルの受理段が未定義" if engine == "claude" else "variant一覧を確認できない"
        if requested in levels:
            continue
        if not levels or unknown:
            reason = unknown or "一覧にモデルまたはeffort情報がない"
            outcome.report_warning(
                f"{key} の {candidate} はeffort {requested} が未確認です（{reason}）",
                next_action="モデル名とeffortを実行先の仕様と照合する",
            )
            continue
        raise ActionableError(
            Check.MISTAKE.explain(f"{key} の {candidate} はeffort {requested} に非対応です。使える値: {', '.join(levels)}。"),
            next_action="候補を直して再保存する",
        )

"""工程別モデルの候補の書式を解釈し、実行系のモデル一覧を取得する。  pyfltr: allow-comment"""

from __future__ import annotations

import subprocess

from agent_toolkit._common import codex_models, effort, model_catalog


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

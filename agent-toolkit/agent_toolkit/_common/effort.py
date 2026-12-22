from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._common import antigravity_cli, codex_models, model_catalog, next_action, process_tree, runtime_environment

ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_CLAUDE_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable"})
_CLAUDE_WITHOUT_XHIGH = frozenset({"claude-opus-4-6", "claude-sonnet-4-6"})


def ordered(values: Iterable[str]) -> tuple[str, ...]:
    supported = set(values)
    return tuple(value for value in ORDER if value in supported)


def relative(current: str | None, direction: str, levels: tuple[str, ...]) -> str:
    if direction not in {"up", "down"}:
        raise ValueError("effort操作はupかdownを指定する")
    if current is None or current not in levels:
        raise ValueError(f"現在のeffort {current!r}の受理段を確認できない")
    index = levels.index(current) + (1 if direction == "up" else -1)
    return levels[min(max(index, 0), len(levels) - 1)]


def catalog_levels(model: str, catalog: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    """Codex model/listの該当モデルの受理値だけを使う。"""
    for item in catalog:
        if item.get("model") == model or item.get("id") == model:
            values = item.get("supportedReasoningEfforts", [])
            return ordered(
                value["reasoningEffort"] for value in values if isinstance(value, dict) and "reasoningEffort" in value
            )
    raise ValueError(f"model/listにモデル{model}が無い")


def fetch_agy_models(key: str = "") -> model_catalog.Catalog:
    environment = antigravity_cli.launch_environment(runtime_environment.environment())
    if key:
        environment["GEMINI_API_KEY"] = key
    try:
        executable = antigravity_cli.binary(environment)
    except FileNotFoundError as error:
        raise next_action.ActionableError(
            "agyがPATHに見つからない", next_action="Antigravity CLIを導入し、`agy models`で一覧を確認する"
        ) from error
    result = process_tree.run_with_timeout(
        [executable, "models"],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
        creationflags=antigravity_cli.CAPTURED_CREATIONFLAGS,
    )
    if result.returncode:
        # CLIの診断原文には認証情報が入る場合があるため、失敗の種類だけを伝える。  # pyfltr: allow-comment
        authentication = re.search(r"auth|log[ -]?in|sign[ -]?in|unauthorized|401|403", result.stderr, re.IGNORECASE)
        raise next_action.ActionableError(
            f"agy modelsが終了{result.returncode}" + ("（認証を確認できない）" if authentication else ""),
            next_action=(
                "Antigravityにログインし直し、`agy models`で一覧を確認する"
                if authentication
                else "このホストで`agy models`を実行し、表示された原因を直す"
            ),
        )
    models: model_catalog.Catalog = {}
    # agent-toolkit/agent_toolkit/_common/effort.py：Antigravity CLIのモデル指定：2026年9月18日  # pyfltr: allow-comment
    for line in result.stdout.splitlines():
        slug, tab, _label = line.strip().partition("\t")
        if not tab or not slug or any(character.isspace() for character in slug):
            continue
        name, _, level = slug.rpartition("-")
        if name and level in ORDER:
            levels = models.get(name) or []
            models[name] = [*levels, level]
        else:
            models.setdefault(slug, None)
    return models


def agy_models() -> model_catalog.Catalog:
    return model_catalog.get("agy", fetch_agy_models)


def cli_levels(engine: str, model: str | None) -> tuple[str, ...]:
    """Claudeの既知モデル、またはCLIが公開するモデル一覧から受理値を求める。"""
    if not model:
        raise ValueError("モデルが未設定のためeffortの段を確認できない")
    if engine == "codex":
        return catalog_levels(model, codex_models.list_models())
    if engine == "claude":
        name = model.removesuffix("[1m]")
        if name in _CLAUDE_WITHOUT_XHIGH:
            return ("low", "medium", "high", "max")
        if name in _CLAUDE_ALIASES or name.startswith("claude-"):
            return ("low", "medium", "high", "xhigh", "max")
        raise ValueError(f"Claudeモデル{model}の受理段が未定義")
    if engine not in {"agy", "opencode"}:
        raise ValueError(f"engine {engine}の受理段が未定義")
    if engine == "agy":
        return ordered(agy_models().get(model) or ())
    return ordered(opencode_variants(model))


def opencode_variants(model: str) -> tuple[str, ...]:
    """上下の順序が定義されていないvariantも直接指定できる。  pyfltr: allow-comment"""
    command = ["opencode", "models", model.split("/", 1)[0], "--verbose"]
    result = process_tree.run_with_timeout(
        command, capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=20
    )
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^\{", result.stdout):
        item, _end = decoder.raw_decode(result.stdout[match.start() :])
        if isinstance(item, dict) and item.get("id") in {model, model.split("/", 1)[1]}:
            variants = item.get("variants")
            return tuple(variants) if isinstance(variants, dict) else ()
    raise ValueError(f"OpenCodeモデル{model}のvariant一覧を確認できない")

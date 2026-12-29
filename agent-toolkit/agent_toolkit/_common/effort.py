from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections.abc import Iterable, Mapping
from typing import Any

from agent_toolkit._common import (
    antigravity_cli,
    codex_models,
    model_catalog,
    next_action,
    process_tree,
    runtime_environment,
    stdio_rpc,
)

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
    for item in catalog:
        if item.get("model") == model or item.get("id") == model:
            values = item.get("supportedReasoningEfforts", [])
            return ordered(
                value["reasoningEffort"] for value in values if isinstance(value, dict) and "reasoningEffort" in value
            )
    raise ValueError(f"model/listにモデル{model}が無い")


def _agy_executable(environment: Mapping[str, str]) -> str:
    try:
        return antigravity_cli.binary(environment)
    except FileNotFoundError as error:
        raise next_action.ActionableError(
            "agyがPATHに見つからない", next_action="Antigravity CLIを導入し、`agy models`で一覧を確認する"
        ) from error


def fetch_agy_api_key_models(key: str) -> model_catalog.Catalog:
    """`agy models`は`GEMINI_API_KEY`を使わずログイン中のサブスクリプションの一覧を返すため、起動と同じACPから取る。
    `session/new`は生成を要求しないが、ホームに会話のファイルを残すので、一時的なホームで開く（agy 1.6.5）。
    pyfltr: allow-comment(外部制約)
    """
    environment = antigravity_cli.launch_environment(runtime_environment.environment())
    executable = _agy_executable(environment)
    with tempfile.TemporaryDirectory(prefix="agy-models-", ignore_cleanup_errors=True) as home:
        environment.update({"HOME": home, "USERPROFILE": home, "GEMINI_API_KEY": key, antigravity_cli.AUTO_UPDATE_ENV: "true"})
        try:
            session = asyncio.run(_open_agy_session(executable, home, environment))
        except ValueError:
            # 診断の原文にはキーが入る場合があるため、失敗したことだけを伝える。 pyfltr: allow-comment(判断の理由)
            raise next_action.ActionableError(
                "Gemini APIキーの接続のモデル一覧を取得できない",
                next_action="このホストの端末で`agy acp`を実行し、起動できなければ表示された原因を直す",
            ) from None
    models = session.get("models")
    available = models.get("availableModels") if isinstance(models, dict) else None
    return _agy_catalog(
        item["modelId"]
        for item in (available if isinstance(available, list) else ())
        if isinstance(item, dict) and isinstance(item.get("modelId"), str)
    )


async def _open_agy_session(executable: str, cwd: str, environment: dict[str, str]) -> dict[str, Any]:
    async with stdio_rpc.connect(
        "Antigravity ACP",
        [executable, "acp"],
        context="agy acp session/new",
        cwd=cwd,
        environment=environment,
        envelope={"jsonrpc": "2.0"},
        creationflags=antigravity_cli.CAPTURED_CREATIONFLAGS,
    ) as client:
        await client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        await client.request("authenticate", {"methodId": antigravity_cli.API_KEY_AUTH})
        return await client.request("session/new", {"cwd": cwd, "mcpServers": []})


def fetch_agy_models() -> model_catalog.Catalog:
    environment = antigravity_cli.launch_environment(runtime_environment.environment())
    executable = _agy_executable(environment)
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
        # CLIの診断原文には認証情報が入る場合があるため、失敗の種類だけを伝える。 pyfltr: allow-comment(判断の理由)
        authentication = re.search(r"auth|log[ -]?in|sign[ -]?in|unauthorized|401|403", result.stderr, re.IGNORECASE)
        raise next_action.ActionableError(
            f"agy modelsが終了{result.returncode}" + ("（認証を確認できない）" if authentication else ""),
            next_action=(
                "Antigravityにログインし直し、`agy models`で一覧を確認する"
                if authentication
                else "このホストで`agy models`を実行し、表示された原因を直す"
            ),
        )
    rows = (line.strip().partition("\t") for line in result.stdout.splitlines())
    return _agy_catalog(slug for slug, tab, _label in rows if tab)


def _agy_catalog(slugs: Iterable[str]) -> model_catalog.Catalog:
    models: model_catalog.Catalog = {}
    # agent-toolkit/agent_toolkit/_common/effort.py：Antigravity CLIのモデル指定：2026年9月18日
    # pyfltr: allow-comment(判断の理由)
    for slug in slugs:
        if not slug or any(character.isspace() for character in slug):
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

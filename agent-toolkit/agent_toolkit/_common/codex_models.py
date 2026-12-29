import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import stdio_rpc
from agent_toolkit._common.next_action import for_error

FAMILIES = frozenset({"astra", "sol", "terra", "luna"})
_VERSIONED_MODEL = re.compile(r"^gpt-(\d+)(?:\.(\d+))?-(astra|sol|terra|luna)$")
_APP_SERVER_COMMAND = ("codex", "app-server", "--stdio")
_CHANGE_CANDIDATES_NEXT_ACTION = (
    "`atk config usage`で工程別の候補を確認し、期間配分を見直すか、`--model-type`で別の候補を指定する"
)


class CatalogResponseError(ValueError):
    pass


class CatalogResolutionError(_next_action.ActionableError):
    pass


def requires_catalog(candidate: tuple[str, str, str]) -> bool:
    engine, model, _effort = candidate
    return engine == "codex" and model in FAMILIES


def needs_catalog(candidates: list[tuple[str, str, str]]) -> bool:
    return any(map(requires_catalog, candidates))


def family_of(model: str) -> str | None:
    if model in FAMILIES:
        return model
    match = _VERSIONED_MODEL.fullmatch(model)
    return match.group(3) if match else None


def versions(family: str, names: set[str]) -> list[str]:
    versions = [
        (int(match[1]), int(match[2] or 0), name)
        for name in names
        if (match := _VERSIONED_MODEL.fullmatch(name)) and match[3] == family
    ]
    return [name for _, _, name in sorted(versions, reverse=True)]


def same_model(selected: str, resolved: str) -> bool:
    if selected == resolved:
        return True
    match = _VERSIONED_MODEL.fullmatch(resolved)
    return selected in FAMILIES and match is not None and match.group(3) == selected


def _latest_model(family: str, catalog: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    by_name = {
        name: item
        for item in catalog
        if item.get("hidden") is not True and isinstance(name := item.get("model") or item.get("id"), str)
    }
    available = versions(family, set(by_name))
    if not available:
        raise ValueError(f"Codex App Serverのmodel/listに利用可能な{family}系列がありません")
    return available[0], by_name[available[0]]


def latest_model(family: str, catalog: list[dict[str, Any]]) -> str:
    return _latest_model(family, catalog)[0]


def resolve_candidate(candidate: tuple[str, str, str], catalog: list[dict[str, Any]]) -> tuple[str, str, str]:
    if not requires_catalog(candidate):
        return candidate
    engine, model, effort = candidate
    try:
        selected_id, selected = _latest_model(model, catalog)
    except ValueError as error:
        raise CatalogResolutionError(str(error), next_action=for_error(error, known=_CHANGE_CANDIDATES_NEXT_ACTION)) from error
    efforts = selected.get("supportedReasoningEfforts")
    if not isinstance(efforts, list) or not any(
        isinstance(item, dict) and item.get("reasoningEffort") == effort for item in efforts
    ):
        raise CatalogResolutionError(
            f"Codexモデル{selected_id}はreasoning effort {effort}を受理しません",
            next_action=_CHANGE_CANDIDATES_NEXT_ACTION,
        )
    return engine, selected_id, effort


def resolve_candidates(candidates: list[tuple[str, str, str]], catalog: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [resolve_candidate(candidate, catalog) for candidate in candidates]


def resolve_available(
    candidates: list[tuple[str, str, str]],
    catalog: list[dict[str, Any]],
    *,
    catalog_error: str | None = None,
) -> tuple[list[tuple[tuple[str, str, str], tuple[str, str, str]]], dict[tuple[str, str, str], str]]:
    resolved: list[tuple[tuple[str, str, str], tuple[str, str, str]]] = []
    excluded: dict[tuple[str, str, str], str] = {}
    for candidate in candidates:
        if catalog_error is not None and requires_catalog(candidate):
            excluded[candidate] = catalog_error
            continue
        try:
            resolved.append((candidate, resolve_candidate(candidate, catalog)))
        except CatalogResolutionError as error:
            excluded[candidate] = str(error)
    return resolved, excluded


async def fetch_catalog(request: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        params: dict[str, Any] = {"limit": 100, "includeHidden": False}
        if cursor is not None:
            params["cursor"] = cursor
        response = await request("model/list", params)
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise CatalogResponseError("Codex App Serverのmodel/listがモデル配列を返しませんでした")
        result.extend(data)
        next_cursor = response.get("nextCursor")
        if next_cursor is None:
            return result
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise CatalogResponseError("Codex App Serverのmodel/listのページ送りが不正です")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


async def with_app_server(
    operation: Callable[[Callable[..., Awaitable[dict[str, Any]]]], Awaitable[Any]],
    *,
    command: tuple[str, ...] | None = None,
    cwd: str | None = None,
    environment: dict[str, str] | None = None,
) -> Any:
    async with stdio_rpc.connect(
        "Codex App Server",
        command if command is not None else _APP_SERVER_COMMAND,
        context="model/list",
        cwd=cwd,
        environment=environment,
    ) as client:
        await client.request(
            "initialize",
            {"clientInfo": {"name": "agent-toolkit-config", "version": "1.0"}, "capabilities": {"experimentalApi": True}},
        )
        await client.notify("initialized", {})
        return await operation(client.request)


async def list_models_from_app_server() -> list[dict[str, Any]]:
    return await with_app_server(fetch_catalog)


def list_models_at(
    command: tuple[str, ...], *, cwd: str | None = None, environment: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    return asyncio.run(with_app_server(fetch_catalog, command=command, cwd=cwd, environment=environment))


def list_models() -> list[dict[str, Any]]:
    try:
        return asyncio.run(list_models_from_app_server())
    except (OSError, ValueError) as error:
        raise _next_action.ActionableError(
            f"Codexの利用可能モデル一覧を取得できません: {error}",
            next_action=(
                for_error(
                    error,
                    hint="`codex login status`で`codex`へのログインを確認して再実行するか、"
                    "`atk config usage`で候補を確認してCodex以外の許可された候補へ切り替える",
                )
            ),
        ) from error

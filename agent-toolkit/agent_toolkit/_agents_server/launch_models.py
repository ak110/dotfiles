from __future__ import annotations

import dataclasses
import datetime
import re
import subprocess
import time
from collections.abc import AsyncIterator, Callable

from agent_toolkit._agents_server import api_credits, backends, codex_providers, engine_availability, gemini
from agent_toolkit._agents_server.codex_protocol import AppServerError
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError
from agent_toolkit._agents_server.state import ModelCandidate, SessionState
from agent_toolkit._atk import (
    claude_connection,
    codex_connection,
    config,
    config_resolution,
    config_settings,
    config_stage_models,
)
from agent_toolkit._common import codex_models, connection_limit, model_catalog, payg_budget, stop_reasons
from agent_toolkit._common.task_documents import LaunchKind

_REJECTED = engine_availability.ENGINE_MODEL_REJECTED_REASON
_VERSION = re.compile(r"([a-z-]+)-(\d+)(?:\.(\d+))?(-[a-z-]+)?")


def connection(engine: str, stage: str, model: str, effort: str | None) -> claude_connection.ConnectionKind:
    if engine == "agy" and (kinds := gemini.start_order(model, effort)):
        return kinds[0]
    if limit := connection_limit.current():
        return limit.kind
    if config_resolution.PAYG_MODE.get() == "only":
        return "payg"
    role = codex_connection.role_of(stage)
    if engine == "codex" and codex_connection.managed() and (entries := codex_providers.ordered_entries(role)):
        return entries[0][0]
    if engine == "claude" and claude_connection.managed() and (choices := claude_connection.candidates(role).connections):
        if role == "delegate":
            choices = api_credits.order(choices, lambda item: item.kind, engine=engine)
        return choices[0].kind
    return "subscription"


def session_scope(session: SessionState) -> str:
    kind = session.gemini_connection or session.claude_connection
    if session.engine == "codex":
        kind = codex_connection.provider_kind(
            session.codex_model_provider, subscription_provider=session.codex_subscription_provider
        )
    return config_stage_models.connection_scope(session.engine, kind if kind in {"credits", "payg"} else "subscription")


def _versions(engine: str, model: str, names: set[str]) -> list[str]:
    if engine == "codex" and (family := codex_models.family_of(model)):
        return codex_models.versions(family, names)
    match = _VERSION.fullmatch(model)
    versions = []
    for name in names:
        other = _VERSION.fullmatch(name)
        if not other:
            continue
        if match:
            if (match[1], match[4]) != (other[1], other[4]):
                continue
        elif not (engine == "agy" and model == other[1] + (other[4] or "")):
            continue
        versions.append((int(other[2]), int(other[3] or 0), name))
    return [name for _, _, name in sorted(versions, reverse=True)]


def alternatives(
    candidate: ModelCandidate, catalog: model_catalog.Catalog | None, rejected: set[str], *, replace: bool
) -> list[ModelCandidate]:
    engine, model, effort = candidate
    available = {
        name
        for name, levels in (catalog or {}).items()
        if (levels is None or effort in levels)
        and name not in rejected
        and not (engine == "codex" and name in codex_models.FAMILIES)
    }
    models = [model]
    if replace:
        for default in config_settings.MODEL_DEFAULTS.values():
            models.extend(name for product, name, _ in config.parse_stage_model_candidates(default) if product == engine)
    result: list[ModelCandidate] = []
    for name in dict.fromkeys(models):
        family = engine == "codex" and name in codex_models.FAMILIES
        if not family and name not in rejected and (catalog is None or name in available):
            result.append((engine, name, effort))
        if family or replace:
            result.extend((engine, version, effort) for version in _versions(engine, name, available))
    return list(dict.fromkeys(result))


@dataclasses.dataclass
class LaunchModels:
    stage: str
    explicit: bool
    configured: bool = False
    replace: bool = False
    user_selected: bool = False
    configured_writing: bool = False

    def inspect_candidates(self, candidates: list[ModelCandidate], launch_kind: LaunchKind) -> None:
        if self.stage not in config_settings.MODEL_TYPES:
            return
        value, origin = config_resolution.stage_model_candidates(self.stage, launch_kind=launch_kind)
        self.configured = set(config.parse_stage_model_candidates(value)) == set(candidates)
        self.user_selected = self.configured and not self.explicit and origin == "user"
        self.configured_writing = self.stage == "write" and self.configured and origin in {"user", "temporary"}
        self.replace = (
            self.configured
            and not self.explicit
            and (origin == "decision" or origin == "initial" and value == config_settings.MODEL_DEFAULTS[f"{self.stage}_model"])
        )

    async def catalog(
        self,
        candidate: ModelCandidate,
        kind: claude_connection.ConnectionKind,
        scope: str,
        backend: Callable[[str], backends.Backend],
    ) -> model_catalog.Catalog | None:
        engine = candidate[0]
        if engine not in config_stage_models.MODEL_CATALOGS:
            return None
        try:
            cached = await run_file_operation(model_catalog.cached, scope)
            # APIキーの接続で使えないモデルは拒否されて候補から外れるため、直接の指定でも一覧で先に確かめる。
            # pyfltr: allow-comment(判断の理由)
            if cached is not None or not (self.configured or engine == "agy" and kind != "subscription"):
                return cached
            if engine == "codex" and kind == "subscription":
                started = time.time()
                items = await backends.model_catalog(backend(engine)).list_models()
                names = config_stage_models.codex_names(items)
                if names:
                    await run_file_operation(model_catalog.save, scope, names, started=started)
                return names
            return await run_file_operation(config_stage_models.connection_catalog, engine, kind, fetch=True)
        except AppServerError, SessionInitializationTimeoutError, OSError, ValueError, subprocess.SubprocessError:
            return None

    async def attempts(
        self,
        batch: list[ModelCandidate],
        mode: config_resolution.PaygMode,
        excluded: dict[ModelCandidate, str],
        skipped: set[ModelCandidate],
        backend: Callable[[str], backends.Backend],
    ) -> AsyncIterator[tuple[int, ModelCandidate, ModelCandidate, str]]:
        for index, original in enumerate(batch):
            if original in skipped:
                continue
            engine = original[0]
            with config_resolution.payg_mode_scope(mode):
                kind = await run_file_operation(connection, engine, self.stage, *original[1:])
                visited: dict[claude_connection.ConnectionKind, tuple[str, model_catalog.Catalog | None]] = {}
                while kind not in visited:
                    scope = await run_file_operation(config_stage_models.connection_scope, engine, kind)
                    visited[kind] = scope, await self.catalog(original, kind, scope, backend)
                    if engine != "agy":
                        break
                    # 一覧を今取り直して候補がないと分かれば、次の接続へ移る。 pyfltr: allow-comment(判断の理由)
                    kind = await run_file_operation(connection, engine, self.stage, *original[1:])
                scope, catalog = visited[kind]
                rejected = await run_file_operation(stop_reasons.rejected_models, scope)
                if engine == "agy" and kind == "payg" and catalog is not None:
                    measured, _ = await run_file_operation(payg_budget.gemini_models)
                    catalog = {name: levels for name, levels in catalog.items() if name in measured}
                options = alternatives(original, catalog, rejected, replace=self.replace)
            if not options or options[0] != original and not codex_models.requires_catalog(original):
                excluded[original] = _REJECTED if original[1] in rejected else "接続先のモデル一覧に候補がない"
            for candidate in options:
                if candidate in skipped:
                    if excluded.get(candidate) == _REJECTED:
                        continue
                    break
                yield index, original, candidate, scope
                if excluded.get(candidate) != _REJECTED:
                    break


def record_rejection(stage: str, launch_kind: LaunchKind, candidate: ModelCandidate, scope: str) -> None:
    stop_reasons.record(stage, launch_kind, candidate, _REJECTED, now=datetime.datetime.now(datetime.UTC), scope=scope)

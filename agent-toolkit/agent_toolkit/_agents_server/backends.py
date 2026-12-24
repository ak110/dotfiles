from __future__ import annotations

import asyncio
import configparser
import pathlib
import sys
import sysconfig
import typing
from collections.abc import Callable
from typing import Any

from agent_toolkit._agents_server import antigravity as antigravity_backend
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import codex as codex_backend
from agent_toolkit._agents_server import engine_types
from agent_toolkit._agents_server import opencode as opencode_backend
from agent_toolkit._agents_server.launch_requests import MODEL_TYPE_NEXT_ACTION
from agent_toolkit._agents_server.session_identity import IdentityValidator
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, ResumePrompt, SessionState
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

CODEX_ENGINE = "codex"


StartCandidateUnavailable = codex_backend.StartCandidateUnavailable


class Backend(typing.Protocol):
    START_FAILURE_EXCLUDES_CANDIDATE: typing.ClassVar[bool]
    INTERRUPT_REQUIRES_TURN_ID: typing.ClassVar[bool]
    ACCEPTS_INPUT_WHILE_RUNNING: typing.ClassVar[bool]

    @staticmethod
    def unavailable_reason(session: SessionState) -> str | None: ...

    async def start(
        self,
        prompt: str,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
    ) -> SessionState: ...

    async def resume(
        self,
        session_id: str,
        prompt: ResumePrompt,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        turn_seq: int = 0,
        fast_mode: bool | None = None,
    ) -> SessionState: ...

    async def send_message(self, session: SessionState, prompt: str) -> engine_types.DeliveryResult: ...

    async def interrupt(self, session: SessionState) -> None: ...

    async def release_session(self, session: SessionState) -> None: ...

    async def close(self) -> None: ...


class ModelCatalog(typing.Protocol):
    async def list_models(self) -> list[dict[str, Any]]: ...


_BACKEND_CLASSES: dict[str, type[Backend]] = {
    "claude": claude_backend.ClaudeServerManager,
    CODEX_ENGINE: codex_backend.AppServerManager,
    "agy": antigravity_backend.AntigravityManager,
    "opencode": opencode_backend.OpenCodeManager,
}

SUPPORTED_ENGINES = frozenset(_BACKEND_CLASSES)


def backend_class(engine: str) -> type[Backend] | None:
    return _BACKEND_CLASSES.get(engine)


def create_backend(
    engine: str,
    sessions: dict[str, SessionState],
    condition: asyncio.Condition,
    *,
    expire_session: Callable[[str], None],
    root_session_id: str | None,
    log_directory: pathlib.Path | None,
    validate_session_id: IdentityValidator | None = None,
) -> Backend:
    if engine == CODEX_ENGINE:
        return codex_backend.AppServerManager(
            sessions,
            condition,
            root_session_id=root_session_id,
            validate_session_id=validate_session_id,
        )
    if engine == "claude":
        return claude_backend.ClaudeServerManager(
            sessions,
            condition,
            expire_session=expire_session,
            root_session_id=root_session_id,
            validate_session_id=validate_session_id,
        )
    if engine == "agy":
        return antigravity_backend.AntigravityManager(
            sessions,
            condition,
            log_directory=log_directory,
            root_session_id=root_session_id,
            validate_session_id=validate_session_id,
        )
    if engine == "opencode":
        return opencode_backend.OpenCodeManager(
            sessions,
            condition,
            log_directory=log_directory / "opencode" if log_directory is not None else None,
            root_session_id=root_session_id,
            validate_session_id=validate_session_id,
        )
    raise ActionableError(Check.MISTAKE.explain(f"unsupported engine: {engine}"), next_action=MODEL_TYPE_NEXT_ACTION)


def start_dependency_failure(engine: str, error: ImportError) -> str | None:
    if engine != "claude":
        return None
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    configuration = pathlib.Path(sys.prefix) / "pyvenv.cfg"
    details = [f"実行中Python={running}"]
    try:
        if configuration.is_file():
            parser = configparser.ConfigParser()
            parser.read_string("[venv]\n" + configuration.read_text(encoding="utf-8"))
            section = parser["venv"]
            configured = section.get("version_info", section.get("version", ""))
            if configured and ".".join(configured.split(".")[:2]) != running:
                details.append(f"仮想環境のPython={configured}で実行系と一致しません")
        if not pathlib.Path(sysconfig.get_path("purelib")).is_dir():
            details.append("実行系が参照するsite-packagesがありません")
    except (OSError, UnicodeError, configparser.Error) as diagnostic_error:
        details.append(f"実行環境のバージョンを確認できません: {diagnostic_error}")
    return (
        f"Claudeの依存を読み込めません: {error}（{'。'.join(details)}）。"
        "ホストを再読み込みするかセッションを再起動して、現在の仮想環境で再実行する"
    )


def interrupt_requires_turn_id(engine: str) -> bool:
    backend_type = backend_class(engine)
    return backend_type is not None and backend_type.INTERRUPT_REQUIRES_TURN_ID


def model_catalog(backend: Backend) -> ModelCatalog:
    return typing.cast(ModelCatalog, backend)

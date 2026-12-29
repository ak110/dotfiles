from collections.abc import Callable, Mapping
from typing import Any, Never

import pytest

from agent_toolkit._atk import claude_connection, config_resolution, usage_refresh
from agent_toolkit._atk.ssh import config_access
from agent_toolkit._common import usage_settings


def _compatible[**P, R](original: Callable[P, R]) -> Callable[[Callable[P, R]], Callable[P, R]]:
    return lambda replacement: replacement


def empty_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    @_compatible(usage_refresh.refresh)
    def refresh(
        *, quiet: bool = False, environment: Mapping[str, str] | None = None, force: bool = False, antigravity: bool = True
    ) -> usage_refresh.RefreshResult:
        return usage_refresh.RefreshResult([])

    monkeypatch.setattr(usage_refresh, "refresh", refresh)


def display(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    @_compatible(usage_refresh.refresh_for_display)
    def refresh_for_display(*, force: bool = False, antigravity: bool = True) -> dict[str, Any]:
        return fields.copy()

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)


def hosts(monkeypatch: pytest.MonkeyPatch, values: tuple[str, ...]) -> None:
    @_compatible(config_access.remote_hosts)
    def remote_hosts() -> tuple[str, ...]:
        return values

    monkeypatch.setattr(config_access, "remote_hosts", remote_hosts)


def snapshot(monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]) -> None:
    def unexpected_write(*_args: object) -> Never:
        raise AssertionError("読み取り専用の設定を更新した")

    @_compatible(config_access.remote_snapshot)
    def remote_snapshot(
        host: str, *, read_only: bool = False, observe_usage: bool = False
    ) -> tuple[dict[str, Any], config_access.ConfigRunner]:
        return data, unexpected_write

    monkeypatch.setattr(config_access, "remote_snapshot", remote_snapshot)


def connections(monkeypatch: pytest.MonkeyPatch, result: claude_connection.Candidates) -> None:
    @_compatible(claude_connection.candidates)
    def candidates(
        role: str,
        *,
        env: Mapping[str, str] | None = None,
        cli: bool = False,
        payg_mode: config_resolution.PaygMode | None = None,
        orchestrator_prefer_payg: bool | None = None,
    ) -> claude_connection.Candidates:
        return result

    monkeypatch.setattr(claude_connection, "candidates", candidates)


def current_display(monkeypatch: pytest.MonkeyPatch, *, include_settings: bool) -> None:
    @_compatible(usage_refresh.refresh_for_display)
    def refresh_for_display(*, force: bool = False, antigravity: bool = True) -> dict[str, Any]:
        fields = usage_settings.read_settings() if include_settings else {}
        return {**fields, "refresh_context": usage_settings.context_id()}

    monkeypatch.setattr(usage_refresh, "refresh_for_display", refresh_for_display)

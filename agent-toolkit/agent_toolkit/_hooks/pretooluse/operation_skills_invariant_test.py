from __future__ import annotations

import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import claude_settings
from agent_toolkit._agents_server import codex as codex_backend
from agent_toolkit._common import delegated_session

_LAUNCH_KIND = delegated_session.LAUNCH_KIND_ENV


@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "shell", "write"])
def test_backends_pass_launch_kind_to_delegate_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: claude_backend.LaunchKind
) -> None:
    monkeypatch.setenv(_LAUNCH_KIND, "explore" if launch_kind == "delegate" else "delegate")
    options = claude_backend._build_options(str(tmp_path), None, None, launch_kind=launch_kind)
    claude_settings.cleanup_settings(options)
    assert options.env[_LAUNCH_KIND] == launch_kind
    assert delegated_session.is_lightweight_delegated(options.env) is (launch_kind != "delegate")


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", None])
async def test_codex_app_server_environment_carries_launch_kind(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, launch_kind: codex_backend.LaunchKind | None
) -> None:
    captured: list[dict[str, str]] = []

    async def fake_exec(*_args: Any, env: dict[str, str], **_kwargs: Any) -> Any:
        captured.append(env)
        raise OSError("起動しない")

    async def close_unstarted(*_args: Any, **_kwargs: Any) -> list[str]:
        return []

    monkeypatch.setenv(_LAUNCH_KIND, "shell")
    monkeypatch.setattr(codex_backend.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(codex_backend.JsonRpcProcess, "close", close_unstarted)
    async with codex_backend.AppServerManager() as manager:
        with pytest.raises(codex_backend.AppServerError):
            if launch_kind is None:
                await manager._ensure_client()
            else:
                await manager._acquire_owned_client("session", launch_kind, cwd=str(tmp_path))
        assert captured[0].get(_LAUNCH_KIND) == launch_kind

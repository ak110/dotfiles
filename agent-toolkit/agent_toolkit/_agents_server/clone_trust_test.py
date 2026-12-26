from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._agents_server import claude, clone_trust, codex
from agent_toolkit._atk import config_settings
from agent_toolkit._common import storage_locations
from agent_toolkit._testing.git_repository import git_output, init_repository

pytestmark = pytest.mark.usefixtures("agents_server_isolation")
_URL = "https://github.com/example/trusted.git"


@pytest.fixture(name="trusted")
def _trusted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("AGENT_TOOLKIT_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.delenv(clone_trust.TRUSTED_PATHS_ENV, raising=False)
    source = init_repository(tmp_path / "trusted", origin=_URL, files={"mise.toml": ""}, commit_message="初期")
    monkeypatch.setenv(
        config_settings.config_env_name("repositories"),
        json.dumps({"github.com/example/trusted": {"edit": "allow", "path": str(source)}}),
    )

    def run_mise(command: list[str], cwd: pathlib.Path, _environment: Mapping[str, str]) -> str:
        if command[1] == "settings":
            return json.dumps([str(tmp_path / "configured")])
        return f"{cwd}: {'trusted' if cwd == source.resolve() else 'untrusted'}\n"

    monkeypatch.setattr(clone_trust, "_run_mise", run_mise)
    monkeypatch.setattr(clone_trust.shutil, "which", lambda *_args, **_kwargs: "mise")
    return source


def _area() -> pathlib.Path:
    area = storage_locations.managed_temp_dir() / "session-example"
    area.mkdir(parents=True, exist_ok=True)
    return area


def _clone(source: pathlib.Path, name: str = "clone") -> pathlib.Path:
    target = _area() / name
    git_output(source, "clone", "--quiet", str(source), str(target))
    return target


def test_clone_of_trusted_repository_keeps_configured_paths(trusted: pathlib.Path, tmp_path: pathlib.Path) -> None:
    clone = _clone(trusted)
    nested = clone / "nested"
    nested.mkdir()

    expected = {clone_trust.TRUSTED_PATHS_ENV: os.pathsep.join([str(tmp_path / "configured"), str(clone.resolve())])}
    assert clone_trust.environment(str(nested)) == expected


def test_inherited_trusted_paths_are_kept(trusted: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = _clone(trusted)
    monkeypatch.setenv(clone_trust.TRUSTED_PATHS_ENV, "/caller/path")

    assert clone_trust.environment(str(clone))[clone_trust.TRUSTED_PATHS_ENV] == f"/caller/path{os.pathsep}{clone.resolve()}"


def test_copied_directory_and_clone_of_clone_are_recognized(trusted: pathlib.Path) -> None:
    copied = _area() / "copied"
    shutil.copytree(trusted, copied)

    assert clone_trust.environment(str(copied))
    assert clone_trust.environment(str(_clone(_clone(trusted), "second")))


@pytest.mark.parametrize("origin", [None, "https://github.com/third-party/tool.git", "self"])
def test_repository_without_trusted_source_is_not_trusted(trusted: pathlib.Path, origin: str | None) -> None:
    del trusted
    path = _area() / "third-party"
    init_repository(path, origin=str(path) if origin == "self" else origin)

    assert not clone_trust.environment(str(path))


def test_directory_outside_managed_temp_is_not_trusted(trusted: pathlib.Path, tmp_path: pathlib.Path) -> None:
    clone = tmp_path / "elsewhere"
    git_output(trusted, "clone", "--quiet", str(trusted), str(clone))

    assert not clone_trust.environment(str(clone))


def test_claude_child_receives_clone_trust(trusted: pathlib.Path) -> None:
    clone = _clone(trusted)
    options = claude._build_options(str(clone), None, None)
    try:
        assert options.env[clone_trust.TRUSTED_PATHS_ENV].endswith(str(clone.resolve()))
    finally:
        claude.claude_settings.cleanup_settings(options)


@pytest.mark.asyncio
async def test_codex_child_receives_clone_trust(trusted: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = _clone(trusted)
    captured: dict[str, str] = {}

    async def spawn(*_args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs["env"])
        raise OSError("起動境界で停止")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with codex.AppServerManager() as manager:
        with pytest.raises(codex.AppServerError, match="failed to start"):
            await manager.start("調査", str(clone))

    assert captured[clone_trust.TRUSTED_PATHS_ENV].endswith(str(clone.resolve()))

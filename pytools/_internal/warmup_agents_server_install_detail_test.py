"""起動の確認の対象と、確認を省く条件。  pyfltr: allow-comment"""

import contextlib
import json
import pathlib
from types import SimpleNamespace

import mcp
import mcp.client.stdio
import pytest
from agent_toolkit._testing import git_repository

from pytools._internal import common as _common
from pytools._internal import post_apply_outcome
from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _check_startup as _CHECK_STARTUP
from pytools._internal.warmup_agents_server import _StartupOutcome as _STARTUP_OUTCOME
from pytools._internal.warmup_agents_server_test_support import (
    _PLUGIN_ID,
    _main_checkout_config,
    _prepared,
    _setup,
    _write_script,
)


def test_startup_cache_ignores_install_detail(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(_warmup.post_apply_cache, "record_path", lambda name: tmp_path / f"{name}.json")
    monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda _prepared, **_kwargs: None)
    started: list[list[str]] = []

    async def startup(command: list[str]):
        started.append(command)
        return _STARTUP_OUTCOME(True, "起動確認済み")

    monkeypatch.setattr(_warmup, "_check_startup", startup)
    monkeypatch.setenv("DOTFILES_PYTOOLS_INSTALL_STATE", "deferred")
    monkeypatch.setenv("DOTFILES_PYTOOLS_INSTALL_DETAIL", "agents-server.exe (PID=1001)")
    assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
    assert len(started) == 1

    monkeypatch.setenv("DOTFILES_PYTOOLS_INSTALL_DETAIL", "agents-server.exe (PID=1002)")
    assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
    assert len(started) == 1

    monkeypatch.setenv("AGENT_TOOLKIT_RUNTIME_DATA", str(tmp_path / "new-runtime"))
    assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
    assert len(started) == 2


@pytest.mark.windows
@pytest.mark.parametrize("cwd_is_primary", [False, True])
@pytest.mark.parametrize(
    "origin",
    [
        "linked",
        "registered-linked",
        "registered-linked-from-primary",
        "primary",
        "unregistered-primary",
        "unregistered-linked",
        "empty-path",
        "unknown",
        "unapproved-install",
    ],
)
def test_warmup_checks_only_registered_locations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, cwd_is_primary: bool, origin: str, caplog: pytest.LogCaptureFixture
) -> None:
    primary = tmp_path / "main"
    linked = tmp_path / "linked"
    primary.mkdir()
    linked.mkdir()
    repository = linked if origin in {"linked", "registered-linked", "unregistered-linked"} else primary
    installed = tmp_path / "claude" / "plugins" / "cache" / "ak110-dotfiles" / "agent-toolkit" / "1.0.0"
    candidate = linked / "agent-toolkit" if origin == "unapproved-install" else installed
    calls = _setup(
        monkeypatch,
        tmp_path,
        installed_plugins={"version": 2, "plugins": {_PLUGIN_ID: [{"installPath": str(candidate)}]}},
    )
    registered = linked if origin.startswith("registered-linked") else primary
    unregistered = origin.startswith("unregistered-") or origin == "empty-path"

    def config():
        if origin == "empty-path":
            return {"repositories": json.dumps({"github.com/ak110/dotfiles": {"path": "", "edit": "allow"}})}
        return {} if unregistered else _main_checkout_config(registered)

    monkeypatch.setattr(_warmup.config_settings, "load_config_strict", config)

    def is_primary(path: pathlib.Path):
        assert unregistered and path == repository
        return path == primary

    monkeypatch.setattr(_warmup, "_is_primary_checkout", is_primary)
    project = repository / "agent-toolkit"
    _write_script(project / _warmup._SCRIPT_RELATIVE)
    _write_script(candidate / "agent_toolkit" / "agents_server_mcp.py")
    agy = primary / "agent-toolkit-agy"
    if origin == "primary":
        _write_script(agy / _warmup._SCRIPT_RELATIVE)
    monkeypatch.chdir(primary if cwd_is_primary else linked)
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: None if origin == "unknown" else repository)
    monkeypatch.setattr(_warmup, "_check_startup", _CHECK_STARTUP)
    saves: list[object] = []
    cleanups: list[pathlib.Path] = []
    monkeypatch.setattr(_warmup.post_apply_cache, "matches", lambda *args: args in saves)
    monkeypatch.setattr(_warmup.post_apply_cache, "save", lambda *args: saves.append(args))
    monkeypatch.setattr(
        _warmup.plugin_warmup,
        "cleanup_prepared",
        lambda _prepared, *, approved_commands: cleanups.extend(pathlib.Path(cmd[-1]) for cmd in approved_commands),
    )
    connections: list[pathlib.Path] = []

    @contextlib.asynccontextmanager
    async def stdio(parameters, **_kwargs):
        connections.append(pathlib.Path(parameters.args[-1]))
        yield (None, None)

    class Client:
        def __init__(self, *_streams):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_failure):
            pass

        async def initialize(self):
            pass

        async def list_tools(self):
            return SimpleNamespace(tools=[object()])

    monkeypatch.setattr(mcp.client.stdio, "stdio_client", stdio)
    monkeypatch.setattr(mcp, "ClientSession", Client)

    assert _warmup.run().failure is None
    blocked = origin in {"linked", "unregistered-linked", "unknown", "registered-linked-from-primary"}
    if blocked:
        assert not _prepared(calls)
        roots = []
    elif origin == "unapproved-install":
        roots = [project]
        assert str(candidate) in caplog.text
        assert "通常のプラグイン配布先と一致しません" in caplog.text
    elif origin in {"unregistered-primary", "empty-path"}:
        roots = [installed]
        assert _prepared(calls) == [str(installed / "agent_toolkit" / "agents_server_mcp.py")]
        assert "agents_serverの起動確認を省略" not in caplog.text
    else:
        roots = [installed, agy, project] if origin == "primary" else [installed, project]
    assert sorted(connections) == sorted(root / "agent_toolkit" / "agents_server_mcp.py" for root in roots)
    assert bool(saves) is not blocked
    assert sorted(cleanups) == sorted(connections)
    if blocked:
        assert "agents_serverの起動確認を省略" in caplog.text
        assert f"登録先: {'なし・未確認' if unregistered else registered}" in caplog.text
        assert f"更新元: {'未確認' if origin == 'unknown' else repository}" in caplog.text
        assert "atk config repos set の --path" in caplog.text
        assert "登録を主checkoutに合わせ、通常どおり更新してください" in caplog.text
        assert "linked worktreeを登録したまま通常の更新で復旧することには対応していません" in caplog.text
    if origin == "unknown":
        assert "起動元のcheckoutを確認できません" in caplog.text


def test_primary_detection_does_not_require_upstream_service_url(tmp_path):
    primary = tmp_path / "primary"
    git_repository.init_repository(primary)
    git_repository.run_git(primary, "remote", "add", "origin", str(tmp_path / "local.git"))
    assert _warmup._is_primary_checkout(primary)

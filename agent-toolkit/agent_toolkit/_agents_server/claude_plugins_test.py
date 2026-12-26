import asyncio
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from agent_toolkit._agents_server import claude_plugins, plugin_root
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._testing.agents_server_support import ManualObserver


def _plugin(root: Path, version: str = "1.0.0") -> Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": version}), encoding="utf-8"
    )
    (root / "skills").mkdir()
    (root / "skills/content.md").write_text("初期内容", encoding="utf-8")
    return root


def _installed(root: Path, **overrides: Any) -> dict[str, Any]:
    return {"id": "agent-toolkit@mine", "enabled": True, "scope": "user", "installPath": str(root), **overrides}


@pytest.fixture(name="inventory")
def _inventory(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(items=[], returncode=0, stdout=None, commands=[])

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        state.commands.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, state.returncode, json.dumps(state.items) if state.stdout is None else state.stdout, ""
        )

    monkeypatch.setattr(claude_plugins.process_tree, "run_with_timeout", run)
    return state


@pytest.fixture(name="manual_observer")
def _manual_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("watchdog.observers.Observer", ManualObserver)


@pytest.fixture(autouse=True)
def _shared_watch_released() -> Iterator[None]:
    yield
    assert claude_plugins._shared_watch.observer is None


def _options(tmp_path: Path, root: Path) -> dict[str, Any]:
    return {
        "cwd": str(tmp_path),
        "cli_path": "selected-claude",
        "plugins": [{"type": "local", "path": str(root)}],
        "setting_sources": ["user"],
        "settings": '{"env":{}}',
    }


@pytest.mark.asyncio
async def test_local_root_and_cli_settings_are_preserved(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        assert options["plugins"][0]["path"] == str(root)
        command, kwargs = inventory.commands[0]
        assert command == [
            "selected-claude",
            "--setting-sources",
            "user",
            "--settings",
            '{"env":{}}',
            "plugin",
            "list",
            "--json",
        ]
        assert kwargs["cwd"] == str(tmp_path)
        (root / "skills/content.md").write_text("更新後の内容", encoding="utf-8")
        await reloader.wait_for_change()
        assert reloader.dirty


@pytest.mark.asyncio
async def test_versioned_input_is_separate_from_server_copy(tmp_path: Path, inventory: SimpleNamespace) -> None:
    original = tmp_path / "cache/mine/agent-toolkit/1.0.0"
    held = _plugin(tmp_path / "held/agent-toolkit")
    (held.parent / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(original), "version": "1.0.0", "root_name": held.name}), encoding="utf-8"
    )
    current = _plugin(tmp_path / "cache/mine/agent-toolkit/2.0.0", "2.0.0")
    (current / "skills/content.md").write_text("現行バージョン", encoding="utf-8")
    (current / ".venv").mkdir()
    (current / ".venv/excluded").touch()
    inventory.items = [_installed(current)]
    options = _options(tmp_path, held)
    reloading = claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop())
    await reloading.prepare()
    async with reloading as reloader:
        mirror = Path(options["plugins"][0]["path"])
        area = mirror.parent
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "現行バージョン"
        assert (held / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        assert not (mirror / ".venv").exists()
        assert not mirror.is_symlink()
        assert reloader.resource_root is not None
        assert (mirror / "skills/content.md").samefile(reloader.resource_root / "skills/content.md")
        assert not reloader.matches(mirror / "skills/content.md")
    assert not area.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_hooks_keep_their_generation_during_switch_and_restore(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def source(version: str) -> Path:
        root = _plugin(tmp_path / "cache/mine/agent-toolkit" / version, version)
        hooks = root / "hooks"
        hooks.mkdir()
        hook = {"command": claude_plugins._CLAUDE_HOOK_LAUNCHER + " " + version}
        (hooks / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [hook]}]}}), encoding="utf-8")
        (hooks / "plugin_launch.ts").write_text(claude_plugins._HOOK_GENERATION_ROOT, encoding="utf-8")
        scripts = root / "scripts"
        scripts.mkdir()
        module = root / "agent_toolkit" / "_common"
        module.mkdir(parents=True)
        (module / "version_probe.py").write_text(f"VERSION={version!r}\n", encoding="utf-8")
        (scripts / "launch.py").write_text(
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
            "from agent_toolkit._common.version_probe import VERSION\nassert VERSION == sys.argv[1]\nprint(VERSION)\n",
            encoding="utf-8",
        )
        return root

    def launch(root: Path) -> tuple[Path, list[str]]:
        config = json.loads((root / "hooks" / "hooks.json").read_bytes())
        args = shlex.split(config["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])
        helper = (root / "hooks" / "plugin_launch.ts").read_text(encoding="utf-8")
        function_root = Path(json.loads(helper.removeprefix("const generationRoot: string = ").removesuffix(";")))
        return function_root, args

    old, new = source("1.0.0"), source("2.0.0")
    inventory.items = [_installed(old)]
    options = _options(tmp_path, old)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        prepared = reloader._stage(new)
        references = (launch(mirror), launch(prepared))
        replace = os.replace
        holes = []

        def at_rename(src, dst):
            replace(src, dst)
            if mirror.exists():
                return
            holes.append(Path(dst).name)
            for function_root, args in references:
                assert (function_root / "skills" / "content.md").is_file()
                for argv in (args, [str(function_root / "scripts" / "launch.py"), args[1]]):
                    result = subprocess.run([sys.executable, "-I", "-S", *argv], capture_output=True, text=True, check=True)
                    assert result.stdout.strip() == args[1]

        monkeypatch.setattr(os, "replace", at_rename)
        reloader._switch(prepared)
        reloader._restore()
        assert holes == ["previous", "rejected"]
        assert launch(mirror) == references[0]
        assert all(root.is_dir() for root, _argv in references)
    assert not mirror.parent.exists()


@pytest.mark.parametrize("failure", ["disabled", "other-project", "ambiguous"])
@pytest.mark.asyncio
async def test_invalid_inventory_never_enables_toolkit(tmp_path: Path, inventory: SimpleNamespace, failure: str) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    if failure == "disabled":
        inventory.items[0]["enabled"] = False
    elif failure == "other-project":
        inventory.items[0].update(scope="project", projectPath=str(tmp_path / "elsewhere"))
    else:
        inventory.items.append(_installed(tmp_path / "other", id="agent-toolkit@other"))
    options = _options(tmp_path, root)
    options["setting_sources"] = ["user", "project"]
    with pytest.raises(claude_plugins.PluginReloadError):
        async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()):
            pytest.fail("不正な導入一覧が受理された")
    assert options["plugins"][0]["path"] == str(root)


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
@pytest.mark.parametrize("at", [1, 2, "allocate"])
async def test_copy_failure_preserves_previous_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace, at: int | str
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock()))
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        (root / "skills/content.md").write_text("更新後", encoding="utf-8")
        reloader.mark_changed()
        generations = tuple(mirror.parent.glob("generation-*"))
        copytree = claude_plugins.shutil.copytree
        allocate = claude_plugins.private_directory.make_temporary
        count = 0

        def copy_failure(from_path: Path, target: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal count
            if from_path in {root, *mirror.parent.glob("generation-*")}:
                count += 1
                if count == at:
                    (target / "partial").touch()
                    raise OSError("コピー失敗")
            return copytree(from_path, target, *args, **kwargs)

        def allocation_failure(area: Path, prefix: str) -> Path:
            if prefix == "mirror-" and at == "allocate":
                raise OSError("コピー失敗")
            return allocate(area, prefix)

        monkeypatch.setattr(claude_plugins.shutil, "copytree", copy_failure)
        monkeypatch.setattr(claude_plugins.private_directory, "make_temporary", allocation_failure)
        with pytest.raises(OSError, match="コピー失敗"):
            await reloader.reload(client)
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        assert not (mirror / "partial").exists()
        assert generations and tuple(mirror.parent.glob("generation-*")) == generations
        assert reloader.dirty
        client._query._send_control_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_observer_threads_are_joined_on_cancel(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    ready = asyncio.Event()
    owner: list[claude_plugins.ClaudePluginReloader] = []

    async def run() -> None:
        async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
            owner.append(reloader)
            ready.set()
            await reloader.wait_for_change()

    task = asyncio.create_task(run())
    await ready.wait()
    observer = claude_plugins._shared_watch.observer
    emitters = list(observer.emitters)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not observer.is_alive()
    assert all(not emitter.is_alive() for emitter in emitters)


def test_source_root_keeps_development_path(tmp_path: Path) -> None:
    assert plugin_root.plugin_source_root(tmp_path) == tmp_path


@pytest.mark.parametrize("new_version", ["1.0.0", "2.0.0"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_reload_switches_complete_input_before_control_request(
    tmp_path: Path, inventory: SimpleNamespace, new_version: str
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        current = root if new_version == "1.0.0" else _plugin(root.parent / new_version, new_version)
        (current / "skills/content.md").write_text("更新後", encoding="utf-8")
        inventory.items = [_installed(current)]
        reloader.mark_changed()

        async def request(payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
            assert payload == {"subtype": "reload_plugins"}
            assert Path(options["plugins"][0]["path"]) == mirror
            assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "更新後"
            assert json.loads((mirror / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"] == new_version
            raise claude_plugins.PluginReloadError("SDK制御リクエスト失敗")

        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(side_effect=request)))
        with pytest.raises(claude_plugins.PluginReloadError, match="SDK制御リクエスト失敗"):
            await reloader.reload(client)
        client._query._send_control_request.assert_awaited_once()
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        assert reloader.dirty


@pytest.mark.asyncio
async def test_settings_and_enabled_plugins_are_watched(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    enabled = tmp_path / "enabled-plugin"
    enabled.mkdir()
    disabled = tmp_path / "disabled-plugin"
    disabled.mkdir()
    elsewhere = tmp_path / "other-project-plugin"
    elsewhere.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    settings = tmp_path / "extra-settings.json"
    settings.write_text("{}", encoding="utf-8")
    inventory.items = [
        _installed(root),
        _installed(enabled, id="other@mine"),
        _installed(disabled, id="disabled@mine", enabled=False),
        _installed(elsewhere, id="other-project@mine", scope="project", projectPath=str(tmp_path / "other")),
    ]
    options = _options(tmp_path, root)
    options.update(settings=str(settings), setting_sources=["user", "project"], env={"CLAUDE_CONFIG_DIR": str(config)})
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        assert reloader.matches(enabled / "skills/new.md")
        assert not reloader.matches(disabled / "skills/new.md")
        assert not reloader.matches(elsewhere / "skills/new.md")
        assert reloader.matches(settings)
        assert reloader.matches(config / "settings.json")
        assert reloader.matches(config / "plugins/installed_plugins.json")
        assert reloader.matches(tmp_path / ".claude/settings.json")
        assert not reloader.matches(tmp_path / ".claude/settings.local.json")
        assert not reloader.matches(root / ".git/index")
        settings.write_text('{"env":{"UPDATED":"1"}}', encoding="utf-8")
        await reloader.wait_for_change()
        assert reloader.dirty


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_changes_are_coalesced_until_reload(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        reloader.mark_changed()
        reloader.mark_changed()
        await reloader.wait_for_change()
        assert reloader.dirty
        waiting = asyncio.create_task(reloader.wait_for_change())
        try:
            await asyncio.sleep(0)
            assert not waiting.done()
        finally:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting


def _response(root: Path, version: str = "1.0.0") -> dict[str, Any]:
    return {
        "plugins": [
            {"name": "agent-toolkit", "path": str(root), "source": "agent-toolkit@inline", "version": version},
            {"name": "cc-plugin-agents-md", "path": "builtin", "source": "cc-plugin-agents-md@builtin"},
        ],
        "error_count": 0,
    }


@pytest.mark.parametrize("new_version", ["1.0.0", "2.0.0"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_successful_reload_confirms_updated_input(tmp_path: Path, inventory: SimpleNamespace, new_version: str) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        initial_resource = reloader.resource_root
        assert initial_resource is not None and initial_resource != mirror
        current = root if new_version == "1.0.0" else _plugin(root.parent / new_version, new_version)
        (current / "skills/content.md").write_text("反映済み内容", encoding="utf-8")
        inventory.items = [_installed(current)]
        reloader.mark_changed()
        await reloader.wait_for_change()

        async def request(payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
            assert payload == {"subtype": "reload_plugins"}
            assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "反映済み内容"
            assert reloader.resource_root == initial_resource
            return _response(mirror, new_version)

        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(side_effect=request)))
        result = await reloader.reload(client)
        assert result["plugins"][0]["version"] == new_version
        assert reloader.resource_root is not None and reloader.resource_root != initial_resource
        assert (initial_resource / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        assert options["plugins"][0]["path"] == str(mirror)
        assert not mirror.is_symlink()
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "反映済み内容"
        assert not (mirror.parent / "previous").exists()
        assert not reloader.dirty
        client._query._send_control_request.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_unchanged_input_reloads_without_copying(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        initial_resource = reloader.resource_root
        generations = sorted(mirror.parent.glob("generation-*"))
        copies: list[Path] = []
        copytree = claude_plugins.shutil.copytree

        def counted(from_path: Path, target: Path, *args: Any, **kwargs: Any) -> Any:
            copies.append(Path(from_path))
            return copytree(from_path, target, *args, **kwargs)

        monkeypatch.setattr(claude_plugins.shutil, "copytree", counted)
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(mirror))))
        trigger = tmp_path / "settings.json"
        reloader.mark_changed(trigger)
        reloader.request_reload()
        session = cast(SessionState, SimpleNamespace(session_id="s1", cli_turn_state="idle", terminal=False))
        with caplog.at_level("INFO", logger="agent-toolkit.agents-server.claude"):
            await reloader.reload_if_idle(client, session)
        client._query._send_control_request.assert_awaited_once()
        assert not copies
        assert reloader.resource_root == initial_resource
        assert sorted(mirror.parent.glob("generation-*")) == generations
        assert not reloader.dirty
        assert f"trigger={trigger}" in caplog.text

        (root / "skills/content.md").write_text("更新後の内容", encoding="utf-8")
        reloader.mark_changed()
        await reloader.reload(client)
        assert copies
        assert reloader.resource_root != initial_resource
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "更新後の内容"


@pytest.mark.parametrize("failure", ["missing", "version", "renamed", "nameless"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_reload_failure_reports_response_entries(tmp_path: Path, inventory: SimpleNamespace, failure: str) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        response = _response(mirror)
        if failure == "missing":
            response["plugins"][0].update(path=str(root), source="agent-toolkit@mine")
        elif failure == "version":
            response["plugins"][0]["version"] = "0.0.0"
        elif failure == "renamed":
            response["plugins"][0].update(name="agent-toolkit-old", path=str(root))
        else:
            del response["plugins"][0]["name"]
            response["plugins"][0]["path"] = str(root)
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=response)))
        with pytest.raises(claude_plugins.PluginReloadError) as raised:
            await reloader.reload(client)
        message = str(raised.value)
        for entry in response["plugins"]:
            for key in ("name", "path", "source"):
                assert json.dumps(entry.get(key), ensure_ascii=False) in message
        assert json.dumps(str(mirror.resolve()), ensure_ascii=False) in message


@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_failed_reload_drops_its_generation_only_before_the_request(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        before = set(mirror.parent.glob("generation-*"))
        (root / "skills/content.md").write_text("未確定内容", encoding="utf-8")
        request = AsyncMock(side_effect=TimeoutError)
        if not sent:
            monkeypatch.setattr(reloader, "_expected_plugins", Mock(side_effect=claude_plugins.PluginReloadError("不正")))
        with pytest.raises((TimeoutError, claude_plugins.PluginReloadError)):
            await reloader.reload(SimpleNamespace(_query=SimpleNamespace(_send_control_request=request)))
        assert request.await_count == sent
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        added = set(mirror.parent.glob("generation-*")) - before
        assert len(added) == sent, "CLIが読んだ可能性のある世代は、フックの起動先なので残す"
    assert not mirror.parent.exists()


@pytest.mark.parametrize("failure", ["error-count", "version", "missing", "unexpected", "shape"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_invalid_reload_response_preserves_old_input(tmp_path: Path, inventory: SimpleNamespace, failure: str) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        (root / "skills/content.md").write_text("未確定内容", encoding="utf-8")
        reloader.mark_changed()
        response = _response(mirror)
        if failure == "error-count":
            response["error_count"] = 1
        elif failure == "version":
            response["plugins"][0]["version"] = "0.0.0"
        elif failure == "missing":
            response["plugins"] = response["plugins"][1:]
        elif failure == "unexpected":
            response["plugins"][0]["path"] = str(tmp_path / "unexpected")
        else:
            del response["error_count"]
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=response)))
        with pytest.raises(claude_plugins.PluginReloadError):
            await reloader.reload(client)
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
        assert not (mirror.parent / "previous").exists()
        assert reloader.dirty


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_change_during_reload_is_kept_pending(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        reloader.mark_changed()

        async def request(_payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
            reloader.mark_changed()
            return _response(root)

        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(side_effect=request)))
        await reloader.reload(client)
        assert reloader.dirty
        await reloader.wait_for_change()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_updated_input_keeps_mcp_on_server_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace
) -> None:
    runtime = _plugin(tmp_path / "held-runtime")
    original_server = {
        "command": "uv",
        "args": ["run", "${CLAUDE_PLUGIN_ROOT}/scripts/launch.py", "agent_toolkit/agents_server_mcp.py"],
    }
    (runtime / ".mcp.json").write_text(json.dumps({"mcpServers": {"agents_server": original_server}}), encoding="utf-8")
    monkeypatch.setattr(plugin_root, "SERVER_PLUGIN_ROOT", runtime)
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    changed_configuration = {
        "mcpServers": {"agents_server": {"command": "changed"}, "other": {"command": "${CLAUDE_PLUGIN_ROOT}/scripts/new-tool"}}
    }
    (root / ".mcp.json").write_text(json.dumps(changed_configuration), encoding="utf-8")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        initial = json.loads((mirror / ".mcp.json").read_text(encoding="utf-8"))
        initial_resource = reloader.resource_root
        assert initial_resource is not None
        current = _plugin(root.parent / "2.0.0", "2.0.0")
        (current / ".mcp.json").write_text(json.dumps(changed_configuration), encoding="utf-8")
        inventory.items = [_installed(current)]
        reloader.mark_changed()
        client = SimpleNamespace(
            _query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(mirror, "2.0.0")))
        )
        await reloader.reload(client)
        updated = json.loads((mirror / ".mcp.json").read_text(encoding="utf-8"))
        assert updated["mcpServers"]["agents_server"] == initial["mcpServers"]["agents_server"]
        assert updated["mcpServers"]["agents_server"]["args"][1] == str(runtime / "scripts/launch.py")
        assert initial["mcpServers"]["other"] == {"command": f"{initial_resource}/scripts/new-tool"}
        assert updated["mcpServers"]["other"] == {"command": f"{reloader.resource_root}/scripts/new-tool"}


@pytest.mark.asyncio
async def test_unreclaimed_cli_keeps_input_but_stops_watch(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    reloader = claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop())
    try:
        await reloader.prepare()
        mirror = Path(options["plugins"][0]["path"])
        observer = claude_plugins._shared_watch.observer
        await reloader.close(retain_input=True)
        assert mirror.is_dir()
        assert not observer.is_alive()
    finally:
        await reloader.close()
    assert not mirror.parent.exists()


@pytest.mark.parametrize("ignored", ["synced", "unknown-scope", "disabled", "other-project", "excluded-source"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_unused_installation_fields_do_not_block_prepare_or_reload(
    tmp_path: Path, inventory: SimpleNamespace, ignored: str
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    extra: dict[str, Any] = {"id": "other@mine", "enabled": True, "scope": "synced", "installPath": ""}
    if ignored == "unknown-scope":
        extra.update(scope="future", installPath={"shape": "external"})
    elif ignored == "disabled":
        extra.update(scope="user", enabled=False, installPath=None)
    elif ignored == "other-project":
        extra.update(scope="project", projectPath=str(tmp_path / "other"), installPath="relative")
    elif ignored == "excluded-source":
        extra.update(scope="local", projectPath=str(tmp_path), installPath="")
    inventory.items = [_installed(root, projectPath={"unused": "user-scope"}, futureField={"format": 2}), extra]
    options = _options(tmp_path, root)
    options["setting_sources"] = ["user", "project"]
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        assert reloader._roots == {root.resolve()}
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(mirror))))
        await reloader.reload(client)
        assert reloader.updated and not reloader.dirty
        assert reloader._roots == {root.resolve()}
        client._query._send_control_request.assert_awaited_once()


def test_watch_targets_skip_paths_with_no_existing_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.new_event_loop()
    try:
        reloader = claude_plugins.ClaudePluginReloader(_options(tmp_path, tmp_path), loop)
        reloader._roots = {tmp_path / "unavailable"}
        monkeypatch.setattr(Path, "is_dir", lambda _path: False)
        assert not reloader._watch_targets()
    finally:
        loop.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_external_inventory_variants_do_not_block_prepare(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    toolkit = _installed(root)
    expected = claude_plugins._InstalledPlugin.model_validate(toolkit)
    options = _options(tmp_path, root)
    options["setting_sources"] = ["user", "project"]
    reloader = claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop())
    fields = ("scope", "enabled", "projectPath", "installPath", "id", "futureField")
    external = _installed(tmp_path / "external", id="other@mine", scope="project", projectPath=str(tmp_path))
    samples: list[dict[str, Any]] = []

    def add_sample(field: str, present: bool, value: Any) -> None:
        extra = external.copy()
        if present:
            extra[field] = value
        else:
            extra.pop(field, None)
        samples.append(extra)

    variants: tuple[object, ...] = (
        None,
        "",
        "future",
        0,
        [],
        -1,
        2**128,
        [1],
        [-1, 0],
        [0, 2**128],
        {},
        {"future": True},
        {"項目": False},
    )
    for field in fields:
        add_sample(field, False, None)
        for variant in variants:
            add_sample(field, True, variant)

    inventory.items = [toolkit, None, *samples]
    assert reloader._inventory()[0] == expected
    async with reloader:
        assert reloader._source == root
        assert reloader._watch_keys is not None


@pytest.mark.parametrize("path", ["", "relative", None, {"shape": "changed"}])
@pytest.mark.asyncio
async def test_selected_installation_path_remains_required(tmp_path: Path, inventory: SimpleNamespace, path: Any) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root, installPath=path)]
    with pytest.raises(ValidationError):
        async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()):
            pytest.fail("不正な利用対象が受理された")


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("failure", ["bad-json", "bad-shape", "nonzero", "timeout", "oserror"])
@pytest.mark.asyncio
async def test_inventory_unavailable_keeps_explicit_input_and_only_disables_watch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inventory: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    versioned: bool,
    failure: str,
) -> None:
    root = _plugin(tmp_path / ("cache/mine/agent-toolkit/1.0.0" if versioned else "checkout"))
    inventory.stdout = {"bad-json": "{", "bad-shape": "{}"}.get(failure)
    inventory.returncode = 1 if failure == "nonzero" else 0
    if failure in {"timeout", "oserror"}:

        def fail(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 30)
            raise OSError("実行ファイルを開始できない")

        monkeypatch.setattr(claude_plugins.process_tree, "run_with_timeout", fail)
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        assert options["plugins"][0]["path"] == str(root)
        assert reloader._watch_keys is None
        assert claude_plugins._shared_watch.observer is None
        reloader.mark_changed()
        assert not reloader.dirty
        assert "変更監視を無効" in caplog.text and "新しい委譲" in caplog.text


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.asyncio
async def test_unreclaimed_inventory_still_fails_and_hands_over_owned_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, versioned: bool
) -> None:
    root = _plugin(tmp_path / ("cache/mine/agent-toolkit/1.0.0" if versioned else "checkout"))
    unreclaimed = claude_plugins.process_tree.ReclaimError(["1234: claude plugin list"], [], context="run_with_timeout")

    def fail(_command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise unreclaimed

    monkeypatch.setattr(claude_plugins.process_tree, "run_with_timeout", fail)
    reloader = claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop())
    with pytest.raises(claude_plugins._PluginCleanupError, match="停止"):
        async with reloader:
            pytest.fail("停止未確認を縮退した")
    assert reloader.unreclaimed == [unreclaimed]


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("failure", ["schedule", "start"])
@pytest.mark.asyncio
async def test_monitor_start_failure_preserves_prepared_input_and_reclaims_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace, versioned: bool, failure: str
) -> None:
    root = _plugin(tmp_path / ("cache/mine/agent-toolkit/1.0.0" if versioned else "checkout"))
    inventory.items = [_installed(root)]
    stopped: list[bool] = []

    class Observer(ManualObserver):
        def schedule(self, *args: Any, **kwargs: Any) -> tuple[str, bool]:
            if failure == "schedule":
                raise OSError("監視先を確保できない")
            return super().schedule(*args, **kwargs)

        def start(self) -> None:
            if failure == "start":
                raise OSError("監視スレッドを開始できない")

        def stop(self) -> None:
            stopped.append(True)

    monkeypatch.setattr("watchdog.observers.Observer", Observer)
    options = _options(tmp_path, root)
    client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock()))
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        input_root = Path(options["plugins"][0]["path"])
        assert (input_root / "skills/content.md").read_text(encoding="utf-8") == "初期内容"

        assert reloader._watch_keys is None and stopped == ([True] if failure == "schedule" else [])
        assert claude_plugins._shared_watch.observer is None

        client._query._send_control_request.return_value = _response(input_root)
        await reloader.reload(client)
        assert reloader.updated and reloader._watch_keys is None
        assert claude_plugins._shared_watch.observer is None
    assert input_root.exists() is not versioned


@pytest.mark.parametrize("source", [None, {"shape": "new"}])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_reload_ignores_unused_source_and_builtin_fields(tmp_path: Path, inventory: SimpleNamespace, source: Any) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        response = _response(root)
        response["plugins"][0].pop("source")
        if source is not None:
            response["plugins"][0]["source"] = source
        response["plugins"][1] = {"path": "builtin", "future": {"format": 2}}
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=response)))
        await reloader.reload(client)
        assert reloader.updated and not reloader.dirty


@pytest.mark.asyncio
async def test_reschedule_failure_keeps_confirmed_reload_and_stops_monitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace
) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        observer = claude_plugins._shared_watch.observer

        def fail(**_kwargs: Any) -> None:
            raise OSError("監視を再開できない")

        monkeypatch.setattr(reloader, "_reschedule", fail)
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(root))))
        await reloader.reload(client)
        assert reloader.updated and reloader._watch_keys is None
        assert not observer.is_alive()


@pytest.mark.parametrize("failure", ["cleanup", "programming"])
@pytest.mark.asyncio
async def test_monitor_cleanup_and_programming_failures_are_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace, failure: str
) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]

    stops: list[bool] = []

    class Observer(ManualObserver):
        def schedule(self, *_args: Any, **_kwargs: Any) -> tuple[str, bool]:
            if failure == "programming":
                raise ValueError("実装不良")
            raise OSError("監視の開始失敗")

        def stop(self) -> None:
            stops.append(True)
            if failure == "cleanup" and len(stops) == 1:
                raise OSError("監視を停止できない")

    monkeypatch.setattr("watchdog.observers.Observer", Observer)
    expected = claude_plugins._PluginCleanupError if failure == "cleanup" else ValueError
    with pytest.raises(expected, match="停止を確認できない|実装不良"):
        async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()):
            pytest.fail("未解決の不良を縮退成功として扱った")
    assert stops == ([True, True] if failure == "cleanup" else [True])


@pytest.mark.asyncio
async def test_connections_share_one_registration_per_watch_target(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    loop = asyncio.get_running_loop()
    first = claude_plugins.ClaudePluginReloader(_options(tmp_path, root), loop)
    second = claude_plugins.ClaudePluginReloader(_options(tmp_path, root), loop)
    try:
        await first.prepare()
        observer = claude_plugins._shared_watch.observer
        registered = len(observer.emitters)
        await second.prepare()
        assert first._watch_keys == second._watch_keys
        assert claude_plugins._shared_watch.observer is observer
        assert len(observer.emitters) == registered == len(first._watch_keys or ())
        await first.close()
        assert len(observer.emitters) == registered
        (root / "skills/content.md").write_text("片方の終了後の更新", encoding="utf-8")
        await second.wait_for_change()
        assert second.dirty and not first.dirty
        await second.close()
        assert not observer.emitters
        assert not observer.is_alive()
        assert claude_plugins._shared_watch.observer is None
    finally:
        await first.close()
        await second.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_reload_accepts_listed_plugin_without_manifest(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    # 2026-11-07のCLI 2.1.319の`claude plugin list --json`で、typescript-lsp@claude-plugins-officialの導入先は
    # LICENSEとREADME.mdだけを持ち、`.claude-plugin/plugin.json`を持たなかった。 pyfltr: allow-comment(外部制約)
    bare = tmp_path / "cache/claude-plugins-official/typescript-lsp/1.0.0"
    bare.mkdir(parents=True)
    (bare / "README.md").write_text("readme", encoding="utf-8")
    inventory.items = [_installed(root), _installed(bare, id="typescript-lsp@claude-plugins-official")]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        for listed in (True, False):
            response = _response(root)
            if listed:
                response["plugins"].extend([{"name": 1, "path": str(bare)}, {"path": None}, None])
            reloader.mark_changed()
            client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=response)))
            await reloader.reload(client)
            assert reloader.updated and not reloader.dirty


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_explicit_plugin_without_manifest_still_fails_reload(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        (root / ".claude-plugin/plugin.json").unlink()
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(root))))
        with pytest.raises(claude_plugins.PluginReloadError, match="マニフェストがない"):
            await reloader.reload(client)
        client._query._send_control_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_reload_is_not_retriggered_by_inventory_in_use_markers(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    original = claude_plugins.process_tree.run_with_timeout

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # CLI 2.1.319の`claude plugin list --json`と同じく、一時ファイルを作成・改名・削除する。
        # pyfltr: allow-comment(外部制約)
        marker = root / ".in_use/4242"
        marker.parent.mkdir(exist_ok=True)
        temporary = marker.with_name("4242.tmp.abcd")
        temporary.write_text("{}", encoding="utf-8")
        temporary.replace(marker)
        marker.unlink()
        return original(command, **kwargs)

    monkeypatch.setattr(claude_plugins.process_tree, "run_with_timeout", run)
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()) as reloader:
        reloader.mark_changed()
        await reloader.wait_for_change()
        client = SimpleNamespace(
            _query=SimpleNamespace(_send_control_request=AsyncMock(side_effect=claude_plugins.PluginReloadError("失敗")))
        )
        with pytest.raises(claude_plugins.PluginReloadError):
            await reloader.reload(client)
        generation = reloader._generation
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reloader.wait_for_change(), timeout=1)
        assert reloader._generation == generation
        (root / "skills/content.md").write_text("入力の変更", encoding="utf-8")
        await reloader.wait_for_change()
        assert reloader._generation > generation


def _marketplaces(path: Path, updated: str, **extra: dict[str, Any]) -> None:
    entries = {
        "mine": {"source": {"source": "directory", "path": "/src"}, "installLocation": "/plugins/mine", "lastUpdated": updated},
        **extra,
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(entries), encoding="utf-8")
    temporary.replace(path)


@pytest.mark.asyncio
async def test_marketplace_timestamp_only_update_does_not_reload(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "checkout")
    inventory.items = [_installed(root)]
    config = tmp_path / "config"
    (config / "plugins").mkdir(parents=True)
    marketplaces = config / "plugins/known_marketplaces.json"
    _marketplaces(marketplaces, "2026-12-09T07:18:50.000Z")
    options = _options(tmp_path, root)
    options.update(env={"CLAUDE_CONFIG_DIR": str(config)})
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        listed = len(inventory.commands)
        _marketplaces(marketplaces, "2026-12-09T07:18:55.000Z")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reloader.wait_for_change(), timeout=1)
        assert not reloader.dirty and len(inventory.commands) == listed, "一覧の取得も再読み込みもしない"

        added = {"source": {"source": "github", "repo": "o/r"}, "installLocation": "/plugins/other", "lastUpdated": "x"}
        _marketplaces(marketplaces, "2026-12-09T07:19:00.000Z", other=added)
        await reloader.wait_for_change()
        assert reloader.dirty, "マーケットプレイスの追加では今と同じく再読み込みする"

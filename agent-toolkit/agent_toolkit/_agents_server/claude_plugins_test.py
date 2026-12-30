import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from agent_toolkit._agents_server import claude_plugins, plugin_binding, plugin_root
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._testing.claude_plugins_support import (
    _installed,
    _options,
    _plugin,
    _response,
)
from agent_toolkit._testing.claude_plugins_support import (
    _inventory as _inventory,
)
from agent_toolkit._testing.claude_plugins_support import (
    _manual_observer as _manual_observer,
)
from agent_toolkit._testing.claude_plugins_support import (
    _shared_watch_released as _shared_watch_released,
)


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
        hook = {"command": plugin_binding.CLAUDE_HOOK_LAUNCHER + " " + version}
        (hooks / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [hook]}]}}), encoding="utf-8")
        (hooks / "plugin_launch.ts").write_text(plugin_binding.HOOK_GENERATION_ROOT, encoding="utf-8")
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


@pytest.mark.parametrize("hook_form", ["launch.py", "atk-launcher"])
@pytest.mark.parametrize("copied_from", ["mirror", "generation"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer", "own_process_tree")
async def test_shared_copy_launches_itself_after_its_conversation_input_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inventory: SimpleNamespace, hook_form: str, copied_from: str
) -> None:
    distribution = Path(__file__).resolve().parents[2]
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    for name in (".mcp.json", "hooks/hooks.json", "hooks/plugin_launch.ts"):
        (root / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(distribution / name, root / name)
    hooks = root / "hooks/hooks.json"
    configuration = json.loads(hooks.read_text(encoding="utf-8"))
    if hook_form == "atk-launcher":
        command = 'atk-launcher "${CLAUDE_PLUGIN_ROOT}" --hook agent_toolkit/hook.py pretooluse'
        configuration["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = command
        configuration["hooks"] = {"PreToolUse": configuration["hooks"]["PreToolUse"]}
        hooks.write_text(json.dumps(configuration), encoding="utf-8")
        server = {"command": "/opt/atk-launcher", "args": ["${CLAUDE_PLUGIN_ROOT}", "agent_toolkit/agents_server_mcp.py"]}
        (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"agents_server": server}}), encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts/launch.py").write_text("print(__file__)\n", encoding="utf-8")
    runtime = tmp_path / "held-runtime"
    shutil.copytree(root, runtime)
    monkeypatch.setattr(plugin_root, "SERVER_PLUGIN_ROOT", runtime)
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        assert reloader.resource_root is not None
        source = mirror if copied_from == "mirror" else reloader.resource_root
        shared = plugin_root.resolve_stable_plugin_root(source, independent=True)
    shutil.rmtree(runtime)
    assert not source.exists()

    def expand(value: str) -> str:
        return value.replace("${CLAUDE_PLUGIN_ROOT}", shared.as_posix())

    commands = [
        shlex.split(expand(hook["command"]))
        for matchers in json.loads((shared / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"].values()
        for matcher in matchers
        for hook in matcher["hooks"]
    ]
    server = json.loads((shared / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["agents_server"]
    commands.append([expand(argument) for argument in server["args"]])
    launchers = {
        f"{argument.removesuffix('/scripts/launch.py')}/scripts/launch.py"
        for command in commands
        for argument in command
        if argument.endswith("/scripts/launch.py") or Path(argument).is_absolute() and argument != "/"
    }
    helper = (shared / "hooks/plugin_launch.ts").read_text(encoding="utf-8")
    generation_root = json.loads(helper.partition("const generationRoot: string = ")[2].partition(";")[0])
    launchers.add(f"{generation_root or shared.as_posix()}/scripts/launch.py")
    assert launchers == {f"{shared.as_posix()}/scripts/launch.py"}
    result = subprocess.run([sys.executable, "-I", "-S", *launchers], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    vanished = {mirror.parent.name.encode(), runtime.name.encode()}
    assert not [path for path in shared.rglob("*") if path.is_file() and any(name in path.read_bytes() for name in vanished)]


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
@pytest.mark.usefixtures("manual_observer")
async def test_resumed_turns_announce_same_existing_root_until_content_changes(
    tmp_path: Path, inventory: SimpleNamespace
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]

    async def announced() -> Path:
        reloader = claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop())
        async with reloader:
            assert reloader.plugin_path is not None
            return reloader.plugin_path

    first = await announced()
    assert (first / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
    assert await announced() == first
    (root / "skills/content.md").write_text("更新後の内容", encoding="utf-8")
    changed = await announced()
    assert changed != first
    assert (changed / "skills/content.md").read_text(encoding="utf-8") == "更新後の内容"
    assert (first / "skills/content.md").read_text(encoding="utf-8") == "初期内容"


@pytest.mark.parametrize("new_version", ["1.0.0", "2.0.0"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_successful_reload_confirms_updated_input(tmp_path: Path, inventory: SimpleNamespace, new_version: str) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        initial_resource, initial_announced = reloader.resource_root, reloader.plugin_path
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
        assert reloader.plugin_path is not None and reloader.plugin_path != initial_announced
        assert (reloader.plugin_path / "skills/content.md").read_text(encoding="utf-8") == "反映済み内容"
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


@pytest.mark.parametrize("failure", ["unchanged", "stage", "cancelled-switch"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_failed_reload_restores_only_a_switched_input(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        content = mirror / "skills/content.md"
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(side_effect=TimeoutError)))
        reloading = asyncio.create_task(reloader.reload(client))
        if failure != "unchanged":
            (root / "skills/content.md").write_text("未確定内容", encoding="utf-8")
        with monkeypatch.context() as patch:
            if failure == "stage":
                patch.setattr(reloader, "_stage", Mock(side_effect=OSError("複製に失敗")))
            if failure == "cancelled-switch":
                loop = asyncio.get_running_loop()
                switch = reloader._switch

                def switch_while_cancelled(generation: Path) -> None:
                    loop.call_soon_threadsafe(reloading.cancel)
                    switch(generation)

                patch.setattr(reloader, "_switch", switch_while_cancelled)
            else:
                previous = mirror.parent / "previous"
                shutil.copytree(mirror, previous)
                (previous / "skills/content.md").write_text("前回の残り", encoding="utf-8")
            with pytest.raises((TimeoutError, OSError, asyncio.CancelledError)):
                await reloading
        assert content.read_text(encoding="utf-8") == "初期内容"

        (root / "skills/content.md").write_text("次に反映する内容", encoding="utf-8")
        client._query._send_control_request = AsyncMock(return_value=_response(mirror))
        await reloader.reload(client)
        assert content.read_text(encoding="utf-8") == "次に反映する内容"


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


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_resumed_skill_can_read_its_previous_base(tmp_path: Path, inventory: SimpleNamespace) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        base = Path(options["plugins"][0]["path"]) / "skills"
        reloader.record_skill()
        generation = reloader.resource_root
    (root / "skills/content.md").write_text("次の版", encoding="utf-8")
    async with claude_plugins.ClaudePluginReloader(_options(tmp_path, root), asyncio.get_running_loop()):
        assert (base / "content.md").read_text(encoding="utf-8") == "初期内容"
        assert (base.parent / ".claude-plugin/plugin.json").is_file()
        assert generation is not None and not generation.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
@pytest.mark.parametrize("invoked", ["neither", "first", "both"])
@pytest.mark.parametrize("share_fails", [False, True])
async def test_bases_sent_before_and_after_reload_survive_close(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, invoked: str, *, share_fails: bool
) -> None:
    root = _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0")
    (root / "skills/old.md").write_text("移動前", encoding="utf-8")
    inventory.items = [_installed(root)]
    options = _options(tmp_path, root)
    if share_fails:
        monkeypatch.setattr(plugin_root, "resolve_stable_plugin_root", Mock(side_effect=OSError("共有失敗")))
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        first = reloader.plugin_path
        if invoked != "neither":
            reloader.record_skill()
        (root / "skills/old.md").unlink()
        (root / "skills/content.md").write_text("更新後", encoding="utf-8")
        client = SimpleNamespace(_query=SimpleNamespace(_send_control_request=AsyncMock(return_value=_response(mirror))))
        await reloader.reload(client)
        second = reloader.plugin_path
        if invoked == "both":
            reloader.record_skill()
    assert first and second
    assert (first / "skills/content.md").read_text(encoding="utf-8") == "初期内容"
    assert (second / "skills/content.md").read_text(encoding="utf-8") == "更新後"
    if invoked != "neither":
        assert (mirror / "skills/old.md").read_text(encoding="utf-8") == "移動前"
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == ("更新後" if invoked == "both" else "初期内容")

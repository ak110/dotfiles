import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import claude_plugins
from agent_toolkit._testing.agents_server_support import ManualObserver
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


@pytest.mark.parametrize("started_from", ["codex-cache", "release"])
@pytest.mark.asyncio
async def test_folder_source_is_followed_without_any_copy(
    tmp_path: Path, inventory: SimpleNamespace, started_from: str
) -> None:
    marketplace = tmp_path / "marketplace"
    first, second = (_plugin(marketplace / f"releases/{name}/agent-toolkit", name) for name in ("1.0.0", "2.0.0"))
    basics = marketplace / "releases/2.0.0/agent-basics"
    basics.mkdir()
    catalogue = marketplace / ".claude-plugin/marketplace.json"
    catalogue.parent.mkdir()

    def publish(root: Path) -> None:
        source = f"./{root.relative_to(marketplace).as_posix()}"
        temporary = catalogue.with_name("temporary")
        temporary.write_text(
            json.dumps({"name": "mine", "plugins": [{"name": "agent-toolkit", "source": source}]}), encoding="utf-8"
        )
        temporary.replace(catalogue)
        removed = tmp_path / "config/plugins/cache/mine"
        inventory.items = [
            _installed(removed / "agent-toolkit/1.0.0", readFromFolder=str(root)),
            _installed(removed / "agent-basics/1.0.0", id="agent-basics@mine", readFromFolder=str(basics)),
        ]

    publish(first)
    known = tmp_path / "config/plugins/known_marketplaces.json"
    known.parent.mkdir(parents=True)
    known.write_text(json.dumps({"mine": {"source": {"source": "directory", "path": str(marketplace)}}}), encoding="utf-8")
    source = first if started_from == "release" else tmp_path / "codex/cache/mine/agent-toolkit/1.0.0"
    held = _plugin(tmp_path / "held/agent-toolkit")
    (held.parent / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(source), "version": "1.0.0", "root_name": held.name}), encoding="utf-8"
    )
    options = _options(tmp_path, held)
    options["env"] = {"CLAUDE_CONFIG_DIR": str(tmp_path / "config")}
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        mirror = Path(options["plugins"][0]["path"])
        assert reloader.matches(basics / "skills/new.md")
        publish(second)
        await asyncio.wait_for(reloader.wait_for_change(), timeout=30)

        async def request(_payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
            return _response(mirror, "2.0.0")

        await reloader.reload(SimpleNamespace(_query=SimpleNamespace(_send_control_request=request)))
        assert json.loads((mirror / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"] == "2.0.0"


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


def test_watch_targets_skip_paths_with_no_existing_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.new_event_loop()
    try:
        reloader = claude_plugins.ClaudePluginReloader(_options(tmp_path, tmp_path), loop)
        reloader._roots = {tmp_path / "unavailable"}
        monkeypatch.setattr(Path, "is_dir", lambda _path: False)
        assert not reloader._watch_targets()
    finally:
        loop.close()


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


class _Marketplace:
    def __init__(self, tmp_path: Path, inventory: SimpleNamespace) -> None:
        self.root = tmp_path / "marketplace"
        self.catalogue = self.root / ".claude-plugin/marketplace.json"
        self.catalogue.parent.mkdir(parents=True)
        self._inventory = inventory
        self._copies = tmp_path / "config/plugins/cache/mine/agent-toolkit/1.0.0"
        known = tmp_path / "config/plugins/known_marketplaces.json"
        known.parent.mkdir(parents=True)
        registered = {"mine": {"source": {"source": "directory", "path": str(self.root)}}}
        known.write_text(json.dumps(registered), encoding="utf-8")
        self.options = _options(tmp_path, _plugin(tmp_path / "cache/mine/agent-toolkit/1.0.0"))
        self.options["env"] = {"CLAUDE_CONFIG_DIR": str(tmp_path / "config")}

    def publish(self, version: str) -> Path:
        release = _plugin(self.root / f"releases/{version}/agent-toolkit", version)
        source = f"./{release.relative_to(self.root).as_posix()}"
        catalogue = {"name": "mine", "plugins": [{"name": "agent-toolkit", "source": source}]}
        self.catalogue.write_text(json.dumps(catalogue), encoding="utf-8")
        self._inventory.items = [_installed(self._copies, readFromFolder=str(release))]
        return release

    def mirrored_version(self) -> str:
        manifest = Path(self.options["plugins"][0]["path"]) / ".claude-plugin/plugin.json"
        return json.loads(manifest.read_text(encoding="utf-8"))["version"]


@pytest.mark.parametrize("vanished_at", ["_select_source", "_stage"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_release_removed_while_starting_is_replaced_by_the_new_one(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, vanished_at: str
) -> None:
    marketplace = _Marketplace(tmp_path, inventory)
    first = marketplace.publish("1.0.0")
    original = getattr(claude_plugins.ClaudePluginReloader, vanished_at)

    def update_before(self: claude_plugins.ClaudePluginReloader, argument: Any) -> Path:
        if first.exists():
            marketplace.publish("2.0.0")
            first.parent.rename(first.parent.with_name(".trash-1.0.0"))
        return original(self, argument)

    monkeypatch.setattr(claude_plugins.ClaudePluginReloader, vanished_at, update_before)
    async with claude_plugins.ClaudePluginReloader(marketplace.options, asyncio.get_running_loop()):
        assert marketplace.mirrored_version() == "2.0.0"


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_missing_release_without_an_update_still_fails(tmp_path: Path, inventory: SimpleNamespace) -> None:
    marketplace = _Marketplace(tmp_path, inventory)
    release = marketplace.publish("1.0.0")
    release.rename(release.with_name("gone"))
    with pytest.raises(claude_plugins.PluginReloadError, match="導入先が存在しない"):
        async with claude_plugins.ClaudePluginReloader(marketplace.options, asyncio.get_running_loop()):
            pytest.fail("導入先がないまま始めた")
    assert len(inventory.commands) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("manual_observer")
async def test_update_before_the_watch_starts_is_reloaded(
    tmp_path: Path, inventory: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    marketplace = _Marketplace(tmp_path, inventory)
    marketplace.publish("1.0.0")
    acquire = claude_plugins._shared_watch.acquire

    def update_before(*args: Any) -> None:
        marketplace.publish("2.0.0")
        acquire(*args)

    monkeypatch.setattr(claude_plugins._shared_watch, "acquire", update_before)
    async with claude_plugins.ClaudePluginReloader(marketplace.options, asyncio.get_running_loop()) as reloader:
        assert reloader.dirty
        await asyncio.wait_for(reloader.wait_for_change(), timeout=30)
        mirror = Path(marketplace.options["plugins"][0]["path"])
        request = AsyncMock(return_value=_response(mirror, "2.0.0"))
        await reloader.reload(SimpleNamespace(_query=SimpleNamespace(_send_control_request=request)))
        assert marketplace.mirrored_version() == "2.0.0"
        assert not reloader.dirty

import asyncio
import contextlib
import json
import pathlib
import shutil
import subprocess
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import claude_agent_sdk
import psutil
import pytest

from agent_toolkit._agents_server import (
    claude,
    claude_plugins,
    claude_stream,
    launch_prompts,
    launch_requests,
    plugin_root,
    service_io,
    service_rpc,
)
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_support import AssistantMessage, ManualObserver, QueueClaudeClient, ResultMessage

# 所有loopと実helperの接続、およびSDK制御リクエストの故障境界を直接検証する。
# pylint: disable=protected-access


pytestmark = pytest.mark.usefixtures("subscription_only_backend")


@pytest.mark.parametrize("layout", ["version", "content", "content-stale", "content-catalogue-ahead"])
@pytest.mark.asyncio
async def test_adopted_cli_reloads_at_its_original_launch_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, layout: str
) -> None:
    def make_plugin(name: str, version: str) -> pathlib.Path:
        root = tmp_path / name
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": "agent-toolkit", "version": version}), encoding="utf-8"
        )
        (root / "skills").mkdir()
        return root

    def release(number: int) -> tuple[pathlib.Path, pathlib.Path]:
        version = f"{number}.0.0"
        if layout == "version":
            root = make_plugin(version, version)
            return root, root
        source = make_plugin(f"releases/content-{number}/agent-toolkit", version)
        shared = make_plugin(f"shared-{number}/agent-toolkit", version)
        (shared.parent / plugin_root._SHARED_MARKER).write_text(
            json.dumps({"root_name": shared.name, "source": str(source)}), encoding="utf-8"
        )
        return source, shared

    started_version = 2 if layout in {"content-stale", "content-catalogue-ahead"} else 1
    old_source, old_root = release(1)
    new_source, new_root = release(started_version + 1)
    later_source, _ = release(started_version + 2)
    basics = tmp_path / "agent-basics"
    (basics / ".claude-plugin").mkdir(parents=True)
    (basics / ".claude-plugin/plugin.json").write_text('{"name":"agent-basics"}', encoding="utf-8")
    (basics / "skills").mkdir()
    installed = old_source if started_version == 1 else release(2)[0]
    if started_version == 2:
        published = new_source if layout == "content-catalogue-ahead" else installed
        catalogue = tmp_path / ".claude-plugin/marketplace.json"
        catalogue.parent.mkdir()
        catalogue.write_text(
            json.dumps(
                {"name": "mine", "plugins": [{"name": "agent-toolkit", "source": str(published.relative_to(tmp_path))}]}
            ),
            encoding="utf-8",
        )
    options_builder = claude._build_options
    starting_root = old_root
    reloaders: list[claude_plugins.ClaudePluginReloader] = []
    reloaded = asyncio.Queue()
    checked = asyncio.Event()
    broker = ResourceBroker("old")
    clients = []
    ended = asyncio.Event()

    def boundary(_session: Any, client: Any) -> None:
        client.pause()
        clients.append(client)
        ended.set()

    def build_options(*args: Any, **kwargs: Any) -> Any:
        options = options_builder(*args, **kwargs)
        options.plugins = [{"type": "local", "path": str(starting_root)}]
        return options

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            await super().prepare()
            shutil.copytree(basics, pathlib.Path(self.options["plugins"][0]["path"]).parent / "agent-basics")
            reloaders.append(self)

        def _inventory(self) -> list[claude_plugins._InstalledPlugin | claude_plugins._WatchPlugin]:
            return [claude_plugins._InstalledPlugin(id="agent-toolkit@mine", installPath=str(installed))]

        async def reload(self, client: Any) -> dict[str, Any]:
            try:
                return await super().reload(client)
            finally:
                checked.set()

    class Client(QueueClaudeClient):
        def __init__(self, options: Any) -> None:
            super().__init__(
                [
                    [
                        claude_agent_sdk.SystemMessage("init", {"session_id": "reload-adoption"}),
                        claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}),
                        claude_agent_sdk.ResultMessage(
                            "success", 1, 1, False, 1, "reload-adoption", result="状態: completed\n結果: 初回"
                        ),
                        claude_agent_sdk.SystemMessage("session_state_changed", {"state": "idle"}),
                    ],
                    [
                        claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}),
                        claude_agent_sdk.ResultMessage(
                            "success", 1, 1, False, 1, "reload-adoption", result="状態: completed\n結果: 後続"
                        ),
                        claude_agent_sdk.SystemMessage("session_state_changed", {"state": "idle"}),
                    ],
                ]
            )
            self.launch_path = pathlib.Path(options.plugins[0]["path"])
            launch_version = json.loads((self.launch_path / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))[
                "version"
            ]
            assert launch_version == f"{started_version}.0.0"
            self._query = SimpleNamespace(_send_control_request=self.control)

        async def connect(self, prompt: Any = None) -> None:
            assert prompt is None
            await super().connect()

        async def query(self, prompt: str, session_id: str = "default") -> None:
            assert session_id == "default"
            await super().query(prompt)

        async def get_context_usage(self) -> dict[str, int]:
            return {"total_tokens": 0, "max_tokens": 200000}

        async def control(self, request: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
            assert request == {"subtype": "reload_plugins"}
            manifest = json.loads((self.launch_path / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
            reloaded.put_nowait(manifest["version"])
            return {"plugins": [{**manifest, "path": str(self.launch_path)}], "error_count": 0}

    async def request(_origin: dict, name: str, params: dict) -> Any:
        return await getattr(broker, name)(**params)

    monkeypatch.setattr(claude, "_build_options", build_options)
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    monkeypatch.setattr(claude_plugins.watchdog.observers, "Observer", ManualObserver)
    monkeypatch.setattr(service_rpc, "request", request)
    async with (
        claude.ClaudeServerManager(client_factory=Client) as first,
        claude.ClaudeServerManager(client_factory=lambda _options: pytest.fail("既存CLIを再起動した")) as second,
    ):
        with service_io.bind(service_io.Runtime("old", {"generation": "old"}, broker, boundary=boundary)):
            session = await first.start("初回", str(tmp_path))
            await asyncio.wait_for(ended.wait(), timeout=5)
            await asyncio.gather(*tuple(first._tasks))
        client = clients[0]
        descriptor = await client.detach()
        assert await client.resource.operation("transfer", expected_owner="old", new_owner="new")
        starting_root = new_root
        with service_io.bind(service_io.Runtime("new", {"generation": "new"}, ResourceBroker("new"))):
            await second.adopt_session(session, descriptor, {})
        installed = new_source
        reloaders[0].mark_changed()
        if len(reloaders) > 1:
            reloaders[1].mark_changed()
        await asyncio.wait_for(checked.wait(), timeout=5)
        assert "claude_plugin_reload_failed" not in caplog.text
        assert await asyncio.wait_for(reloaded.get(), timeout=5) == f"{started_version + 1}.0.0"
        installed = later_source
        reloaders[0].mark_changed()
        assert await asyncio.wait_for(reloaded.get(), timeout=5) == f"{started_version + 2}.0.0"
        assert (await second.send_message(session, "後続"))["delivery"] == "reply_started"
        async with second._condition:
            await asyncio.wait_for(second._condition.wait_for(lambda: session.result_available), timeout=5)
        assert session.agent_message == "状態: completed\n結果: 後続"
        assert "claude_plugin_reload_failed" not in caplog.text
    assert not broker._resources
    assert len(reloaders) == 1
    assert json.loads((old_root / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"


@pytest.mark.parametrize("unmatched", ["checkout", "ambiguous"])
@pytest.mark.asyncio
async def test_held_plugin_keeps_explicit_input_without_unique_matching_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, unmatched: str
) -> None:
    explicit = tmp_path / "shared/agent-toolkit"
    checkout = tmp_path / "develop/agent-toolkit"
    old_install = tmp_path / "releases/previous/agent-toolkit"
    current = tmp_path / "releases/current/agent-toolkit"
    for root in (explicit, checkout, old_install, current):
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin/plugin.json").write_text('{"name":"agent-toolkit","version":"1.0.0"}', encoding="utf-8")
    (explicit.parent / plugin_root._SHARED_MARKER).write_text(
        json.dumps({"root_name": explicit.name, "source": str(checkout if unmatched == "checkout" else old_install)}),
        encoding="utf-8",
    )
    catalogue = tmp_path / ".claude-plugin/marketplace.json"
    catalogue.parent.mkdir()
    catalogue.write_text(
        json.dumps({"name": "mine", "plugins": [{"name": "agent-toolkit", "source": str(current.relative_to(tmp_path))}]}),
        encoding="utf-8",
    )
    installed = [claude_plugins._InstalledPlugin(id="agent-toolkit@mine", installPath=str(current))]
    if unmatched == "ambiguous":
        installed.append(claude_plugins._InstalledPlugin(id="agent-toolkit@other", installPath=str(checkout)))
    monkeypatch.setattr(claude_plugins.ClaudePluginReloader, "_inventory", lambda _self: installed)
    monkeypatch.setattr(claude_plugins.watchdog.observers, "Observer", ManualObserver)

    options = {"cwd": str(tmp_path), "plugins": [{"type": "local", "path": str(explicit)}]}
    async with claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop()) as reloader:
        assert reloader.plugin_path == explicit
        assert reloader.resource_root is None


@pytest.mark.parametrize("versioned_input", [False, True])
@pytest.mark.asyncio
async def test_plugin_reload_waits_for_idle_and_precedes_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, versioned_input: bool
) -> None:
    changed = asyncio.Event()
    observed = asyncio.Event()
    reloaded = asyncio.Event()
    closed = asyncio.Event()
    order: list[str] = []
    mirror = tmp_path / "input/agent-toolkit"
    generation = mirror.with_name("generation-initial")
    for root, name in (
        (mirror, "agent-toolkit"),
        (generation, "agent-toolkit"),
        (mirror.with_name("agent-basics"), "agent-basics"),
    ):
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin/plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
        (root / "skills").mkdir()

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            if versioned_input:
                self.options["plugins"][0]["path"] = str(mirror)
                self.resource_root = generation

        async def wait_for_change(self) -> None:
            await changed.wait()
            changed.clear()
            observed.set()

        async def reload(self, client: Any) -> dict[str, Any]:
            del client
            order.append("reload")
            reloaded.set()
            return {}

        async def close(self, *, retain_input: bool = False) -> None:
            assert not retain_input
            closed.set()

    class Client(QueueClaudeClient):
        async def query(self, prompt: str) -> None:
            order.append("query")
            await super().query(prompt)

    # session_state_changedはCLIが報告する同じSystemMessage形式で渡す。
    client = Client(
        [
            [
                claude_agent_sdk.SystemMessage("init", {"session_id": "reload-order"}),
                claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}),
                AssistantMessage("作業中"),
            ],
            [AssistantMessage("継続"), ResultMessage("状態: completed\n結果: 完了")],
        ]
    )
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        original = launch_prompts.plugin_resource_instructions(claude.plugin_roots.SERVER_PLUGIN_ROOT, "claude", str(tmp_path))
        session = await backend.start(launch_requests.wrap_delivery_body(original + "\n\n初回"), str(tmp_path))
        assert client.queries[0].count("agent-toolkit plugin root:") == 1
        if versioned_input:
            assert f"agent-toolkit plugin root: {generation}\n" in client.queries[0]
        changed.set()
        await asyncio.wait_for(observed.wait(), timeout=2)
        assert order == ["query"]
        client.messages.put_nowait(ResultMessage("状態: completed\n結果: 初回完了"))
        client.messages.put_nowait(claude_agent_sdk.SystemMessage("session_state_changed", {"state": "idle"}))
        await asyncio.wait_for(reloaded.wait(), timeout=2)
        response = await backend.send_message(session, "後続")
        assert response["delivery"] == "reply_started"
        assert order == ["query", "reload", "query"]
    assert closed.is_set()
    assert client.disconnected
    assert client.readers == 0


@pytest.mark.parametrize("failure", ["manifest", "copy", "sdk", "inventory"])
@pytest.mark.asyncio
async def test_reload_failure_keeps_connection_and_completes_followup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, failure: str
) -> None:
    """実helperの更新失敗を所有loopへ渡し、同じ接続の後続queryと旧入力を保持する。"""
    changed = asyncio.Event()
    attempted = asyncio.Event()
    reloaders: list[claude_plugins.ClaudePluginReloader] = []
    root = tmp_path / "cache/mine/agent-toolkit/1.0.0"
    (root / ".claude-plugin").mkdir(parents=True)
    manifest = root / ".claude-plugin/plugin.json"
    manifest.write_text(json.dumps({"name": "agent-toolkit", "version": "1.0.0"}), encoding="utf-8")
    (root / "skills").mkdir()
    (root / "skills/content.md").write_text("旧入力", encoding="utf-8")
    broken = False

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            self.options["plugins"] = [{"type": "local", "path": str(root)}]
            await super().prepare()
            basics = pathlib.Path(self.options["plugins"][0]["path"]).parent / "agent-basics"
            (basics / ".claude-plugin").mkdir(parents=True)
            (basics / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "agent-basics"}), encoding="utf-8")
            (basics / "skills").mkdir()
            reloaders.append(self)

        def _inventory(self) -> list[claude_plugins._InstalledPlugin | claude_plugins._WatchPlugin]:
            if broken and failure == "inventory":
                raise ValueError("不正な導入一覧")
            return [claude_plugins._InstalledPlugin(id="agent-toolkit@mine", installPath=str(root))]

        async def wait_for_change(self) -> None:
            await changed.wait()
            changed.clear()

        async def reload_if_idle(self, client: Any, session: Any) -> None:
            await super().reload_if_idle(client, session)
            if broken:
                attempted.set()

    async def control(_payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("SDK制御リクエストの失敗")

    def copy_failure(_source: pathlib.Path, _target: pathlib.Path, **_kwargs: Any) -> None:
        raise OSError("複製失敗")

    class Client(QueueClaudeClient):
        _query = SimpleNamespace(_send_control_request=control)

    client = Client(
        [
            [
                claude_agent_sdk.SystemMessage("init", {"session_id": "reload-failure"}),
                ResultMessage("状態: completed\n結果: 初回完了"),
            ],
            [AssistantMessage("同じ接続の成果"), ResultMessage("状態: completed\n結果: 完了")],
        ]
    )
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    monkeypatch.setattr(claude_plugins.watchdog.observers, "Observer", ManualObserver)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = await backend.start("初回", str(tmp_path))
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        reloader = reloaders[0]
        mirror = pathlib.Path(reloader.options["plugins"][0]["path"])
        broken = True
        if failure == "manifest":
            manifest.write_text("{", encoding="utf-8")
        elif failure == "copy":
            monkeypatch.setattr(claude_plugins.shutil, "copytree", copy_failure)
        reloader.mark_changed()
        changed.set()
        await asyncio.wait_for(attempted.wait(), timeout=5)
        assert reloader.dirty and not reloader.updated
        assert (mirror / "skills/content.md").read_text(encoding="utf-8") == "旧入力"
        assert (await backend.send_message(session, "後続"))["delivery"] == "reply_started"
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        assert session.status == "completed" and session.agent_message == "状態: completed\n結果: 完了"
        assert session.session_id == "reload-failure" and len(client.queries) == 2
    assert client.disconnected and client.readers == 0


@pytest.mark.parametrize("monitor_failure", [False, True])
@pytest.mark.asyncio
async def test_real_prepare_inventory_and_optional_monitor_preserve_backend_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, monitor_failure: bool
) -> None:
    source = tmp_path / "cache/mine/agent-toolkit/1.0.0"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": "1.0.0"}), encoding="utf-8"
    )
    (source / "skills").mkdir()
    reloaders: list[claude_plugins.ClaudePluginReloader] = []
    inventory_calls: list[list[str]] = []
    control_calls: list[dict[str, str]] = []
    reloaded = asyncio.Event()
    stopped: list[bool] = []

    def inventory(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        inventory_calls.append(command)
        # 2.1.319で観測した同期2項目の形と、別の対象外形態を混在させる。
        entries = [
            {"id": "agent-toolkit@mine", "scope": "user", "enabled": True, "installPath": str(source)},
            {"id": "agent-toolkit@synced", "scope": "synced", "enabled": True, "installPath": ""},
            {"id": "agent-basics@synced", "scope": "synced", "enabled": True, "installPath": ""},
            {"id": "disabled@mine", "scope": "user", "enabled": False, "installPath": None},
        ]
        return subprocess.CompletedProcess(command, 0, json.dumps(entries), "")

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            self.options["plugins"] = [{"type": "local", "path": str(source)}]
            await super().prepare()
            basics = pathlib.Path(self.options["plugins"][0]["path"]).parent / "agent-basics"
            (basics / ".claude-plugin").mkdir(parents=True)
            (basics / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "agent-basics"}), encoding="utf-8")
            (basics / "skills").mkdir()
            reloaders.append(self)

        def _inventory(self) -> list[claude_plugins._InstalledPlugin | claude_plugins._WatchPlugin]:
            with patch.object(claude_plugins.process_tree, "run_with_timeout", inventory):
                return super()._inventory()

    class UnavailableObserver(ManualObserver):
        def start(self) -> None:
            raise OSError("fixture: monitor unavailable")

        def stop(self) -> None:
            stopped.append(True)

    async def control(payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        control_calls.append(payload)
        mirror = pathlib.Path(reloaders[0].options["plugins"][0]["path"])
        reloaded.set()
        return {
            "plugins": [{"name": "agent-toolkit", "path": str(mirror), "version": "1.0.0"}, {"path": "builtin"}],
            "error_count": 0,
        }

    class Client(QueueClaudeClient):
        _query = SimpleNamespace(_send_control_request=control)

    client = Client(
        [
            [
                claude_agent_sdk.SystemMessage("init", {"session_id": "inventory-boundary"}),
                ResultMessage("状態: completed\n結果: 初回完了"),
            ],
            [AssistantMessage("同じ接続の成果"), ResultMessage("状態: completed\n結果: 後続完了")],
        ]
    )
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    monkeypatch.setattr(
        claude_plugins.watchdog.observers, "Observer", UnavailableObserver if monitor_failure else ManualObserver
    )
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = await backend.start("初回", str(tmp_path))
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        reloader = reloaders[0]
        mirror = pathlib.Path(reloader.options["plugins"][0]["path"])
        assert mirror.is_dir() and reloader._roots <= {source.resolve()}
        if monitor_failure:
            assert reloader._watch_keys is None and not stopped
        else:
            reloader.mark_changed()
            await asyncio.wait_for(reloaded.wait(), timeout=5)
        assert (await backend.send_message(session, "後続"))["delivery"] == "reply_started"
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        assert session.session_id == "inventory-boundary" and session.agent_message == "状態: completed\n結果: 後続完了"
        assert len(client.queries) == 2
    assert len(inventory_calls) == (1 if monitor_failure else 2)
    assert len(control_calls) == (0 if monitor_failure else 1)
    assert client.disconnected and client.readers == 0
    assert not mirror.exists()


@pytest.mark.parametrize(
    ("failure", "disconnect_timeout"),
    [
        pytest.param("monitor-stop", False, id="monitor-stop"),
        *[
            pytest.param(
                failure,
                delayed,
                id=failure + ("-disconnect-timeout" if delayed else ""),
                marks=(
                    pytest.mark.cpu_limit(
                        2.0,
                        reason="実survivorを所有タスクへ渡し、回収完了後だけ所有を解く境界（Linux CPU合計最大0.780010秒）。",
                    )
                    if failure == "inventory-unreclaimed"
                    else ()
                ),
            )
            for failure in ("inventory-unreclaimed", "inventory-unresolved", "inventory-unreaped-child")
            for delayed in (False, True)
        ],
    ],
)
@pytest.mark.asyncio
async def test_unconfirmed_cleanup_blocks_followup_and_reaches_owner_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
    failure: str,
    disconnect_timeout: bool,
) -> None:
    source = tmp_path / "checkout/agent-toolkit"
    for name in ("agent-toolkit", "agent-basics"):
        root = source.parent / name
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin/plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
        (root / "skills").mkdir()
    reloaders: list[claude_plugins.ClaudePluginReloader] = []
    closed = asyncio.Event()
    disconnect_cancelled = asyncio.Event()
    stops: list[bool] = []

    survivor = None
    if failure == "inventory-unreclaimed":
        owned = contextlib.ExitStack()
        request.addfinalizer(owned.close)
        survivor = owned.enter_context(late_descendant.held_process(tmp_path))

        def reap_survivor() -> None:
            assert survivor is not None
            survivor.kill()
            survivor.wait()

        request.addfinalizer(reap_survivor)
    else:

        def empty_tree(root: object, *, known: object = (), **_kwargs: object) -> claude_plugins.process_tree.TreeStopResult:
            assert root is None and not known
            return claude_plugins.process_tree.TreeStopResult([], [], [])

        monkeypatch.setattr(claude_plugins.process_tree, "stop_tree", empty_tree)

    class HeldChild:
        """待機が時間切れのまま回収できない一覧取得の直接の子。zombie表示でpsutilの残存判定から外れる状態を表す。"""

        pid = -1
        args = ["claude", "plugin", "list", "--json"]
        released = False

        def wait(self, timeout: float | None = None) -> int:
            if not self.released:
                raise subprocess.TimeoutExpired(self.args, timeout or 0)
            return 0

        def kill(self) -> None:
            pass

        def poll(self) -> int | None:
            return 0 if self.released else None

    held_child = HeldChild()

    class Observer(ManualObserver):
        def stop(self) -> None:
            stops.append(True)
            if failure == "monitor-stop" and len(stops) == 1:
                raise OSError("監視を停止できない")

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            self.options["plugins"] = [{"type": "local", "path": str(source)}]
            await super().prepare()
            reloaders.append(self)

        def _inventory(self) -> list[claude_plugins._InstalledPlugin | claude_plugins._WatchPlugin]:
            def inventory(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                if failure == "inventory-unreclaimed" and reloaders:
                    assert survivor is not None

                    raise claude_plugins.process_tree.ReclaimError(
                        [f"{survivor.pid}: claude"], [psutil.Process(survivor.pid)], context="run_with_timeout"
                    )
                if failure == "inventory-unresolved" and reloaders:
                    raise claude_plugins.process_tree.ReclaimError(
                        ["生成の停止を確認できない: scan failure"], [], context="run_with_timeout", unresolved=["scan failure"]
                    )
                if failure == "inventory-unreaped-child" and reloaders:
                    # 子孫が無く生成停止も確認済みでも、直接の子の回収待ちは所有タスクの再試行まで届く。
                    raise claude_plugins.process_tree.ReclaimError(
                        [f"{held_child.pid}: claude"], [], context="run_with_timeout", child=cast(Any, held_child)
                    )
                entries = [{"id": "agent-toolkit@mine", "scope": "user", "enabled": True, "installPath": str(source)}]
                return subprocess.CompletedProcess(command, 0, json.dumps(entries), "")

            with patch.object(claude_plugins.process_tree, "run_with_timeout", inventory):
                return super()._inventory()

        def _reschedule(self) -> None:
            if failure == "monitor-stop":
                raise OSError("再監視を開始できない")
            super()._reschedule()

        async def close(self, *, retain_input: bool = False) -> None:
            await super().close(retain_input=retain_input)
            closed.set()

    async def control(_payload: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        return {"plugins": [{"name": "agent-toolkit", "path": str(source)}], "error_count": 0}

    class Client(QueueClaudeClient):
        _query = SimpleNamespace(_send_control_request=control)

        async def disconnect(self) -> None:
            await super().disconnect()
            if disconnect_timeout:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    disconnect_cancelled.set()
                    raise

    client = Client(
        [
            [
                claude_agent_sdk.SystemMessage("init", {"session_id": "monitor-cleanup"}),
                ResultMessage("状態: completed\n結果: 初回完了"),
            ]
        ]
    )
    monkeypatch.setattr(claude_plugins.watchdog.observers, "Observer", Observer)
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = await backend.start("初回", str(tmp_path))
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        owner = next(task for task in backend._tasks if backend._task_sessions.get(task) == session.session_id)
        reloaders[0].request_reload()
        with pytest.raises(claude.SessionOwnerGoneError):
            await backend.send_message(session, "後続")
        # queryの拒否は所有タスクの回収より先に返る。SDKの実際の5秒期限と子孫回収を待って検証する。
        await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), timeout=15)
        assert closed.is_set()
        assert disconnect_cancelled.is_set() == disconnect_timeout
        assert session.status == "failed" and len(client.queries) == 1
        assert stops == ([True, True] if failure == "monitor-stop" else [True])
        if failure == "inventory-unreclaimed":
            assert survivor is not None
            assert survivor.wait(timeout=10) is not None
            assert session.session_id not in backend._residual_processes
        if failure == "inventory-unresolved":
            # 未確認の理由は既知対象の回収では解消せず、同じ会話の再開前の停止で失敗し続ける。
            assert backend._reclaim_failures[session.session_id][0].unresolved == ["scan failure"]
            with pytest.raises(claude.session_errors.DelegateBackendError, match="scan failure"):
                await backend._stop_owned_task(session.session_id)
            backend._reclaim_failures.clear()
            backend._residual_processes.clear()
        if failure == "inventory-unreaped-child":
            # 直接の子の回収を確認できるまで再開前の停止は失敗し、回収できた後に所有状態を解く。
            with pytest.raises(claude.session_errors.DelegateBackendError, match="終了できなかった"):
                await backend._stop_owned_task(session.session_id)
            assert session.session_id in backend._residual_processes
            held_child.released = True
            await backend._stop_owned_task(session.session_id)
            assert session.session_id not in backend._residual_processes
            assert session.session_id not in backend._reclaim_failures
    assert client.disconnected and client.readers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("remove", ["before", "after", "never"])
async def test_collected_session_reloads_when_work_directory_returns(monkeypatch, tmp_path, remove):
    cwd = tmp_path / "work"
    cwd.mkdir()
    versions = ["旧版"]
    reloaders = []

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self):
            reloaders.append(self)

        async def reload(self, client):
            assert cwd.is_dir()
            versions.append("新版")
            return {}

    class Client(QueueClaudeClient):
        async def query(self, prompt):
            await super().query(prompt)
            self.messages.put_nowait(ResultMessage("状態: completed\n結果: " + versions[-1]))

    client = Client([[claude_agent_sdk.SystemMessage("init", {"session_id": "reload-cwd"})], []])
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = await backend.start("初回", str(cwd))
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        assert session.agent_message.endswith("旧版")
        session.result_delivered = True
        reloader = reloaders[0]
        if remove == "before":
            cwd.rmdir()
        reloader.request_reload()
        if remove == "after":
            cwd.rmdir()
        for _ in range(2):
            await reloader.reload_if_idle(client, session)
        if remove != "never":
            assert reloader.pending and versions == ["旧版"]
            cwd.mkdir()
        assert (await backend.send_message(session, "後続"))["delivery"] == "reply_started"
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        assert session.agent_message.endswith("新版")
        assert not reloader.pending
    for _ in range(2):
        reloader.mark_changed()
        await reloader.reload_if_idle(client, session)
    assert versions == ["旧版", "新版"]

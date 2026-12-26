import json
import pathlib
import subprocess

import pytest

from pytools._internal import setup_desktop_commander_mcp as setup

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_REAL_PREREQUISITES = setup._prerequisites
_LAUNCH = (pathlib.Path("node.exe"), pathlib.Path("supergateway.js"), pathlib.Path("desktop-commander.js"))


class _Host:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tasks: dict[str, dict[str, object]]) -> None:
        self.tasks = tasks
        self.running = set(tasks)
        self.operations: list[str] = []
        monkeypatch.setattr(setup, "_read_tasks", lambda: {name: dict(item) for name, item in self.tasks.items()})
        monkeypatch.setattr(setup, "_register", self._register)
        monkeypatch.setattr(setup, "_invoke", self._invoke)
        monkeypatch.setattr(setup, "_run_powershell", self._run_powershell)

    def _register(self, name: str, definition: dict[str, object]) -> None:
        self.operations.append(f"register {name}")
        self.tasks[name] = dict(definition)

    def _invoke(self, command: str) -> str:
        for name in setup.TASK_NAMES:
            if command == f"$DesktopCommanderMcpTaskNames = @('{name}'); Invoke-DesktopCommanderMcpStop":
                self.operations.append(f"stop {name}")
                if name not in self.running:
                    return ""
                _mark(name)
                self.running.remove(name)
                return name + "\r\n"
        raise AssertionError(f"post-applyの工程は起動しない: {command}")

    def _run_powershell(self, body: str, failure: str) -> str:
        del failure
        self.operations.append(body)
        return ""


@pytest.fixture(name="stheno")
def _stheno(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setattr(setup.host_roles.socket, "gethostname", lambda: "Stheno")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "public_host").write_text("pc.example.ts.net\n", encoding="utf-8")
    (conf / "owner_code").write_text("secret\n", encoding="utf-8")
    (conf / "master_bearer").write_text("test-master", encoding="utf-8")
    (conf / "cookie_secret").write_text("test-cookie", encoding="utf-8")
    (conf / "store.json").write_text('{"access": {}}', encoding="utf-8")
    monkeypatch.setenv("MCP_PROXY_CONF", str(conf))
    monkeypatch.setattr(setup, "_prerequisites", lambda: _LAUNCH)
    monkeypatch.setattr(
        setup.desktop_commander_runtime, "prepare", lambda *args: (pathlib.Path("pytools/Scripts/pythonw.exe"), *args)
    )
    monkeypatch.setattr(setup.desktop_commander_runtime, "collect", lambda _path: None)
    return conf


def _mark(name: str) -> None:
    marker = setup.marker_path(name)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


def _desired() -> dict[str, dict[str, object]]:
    return setup._desired_tasks(*_LAUNCH, pathlib.Path("pytools/Scripts/pythonw.exe"))


def test_new_host_registers_both_tasks_and_leaves_start_to_common_resume(
    monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path
) -> None:
    for name in ("master_bearer", "cookie_secret", "store.json"):
        (stheno / name).unlink()
    host = _Host(monkeypatch, {})
    outcome = setup.run()
    assert outcome.failure is None
    assert outcome.changed is True
    assert host.operations == ["register DesktopCommanderBridge", "register McpAuthProxy"]
    for name in setup.TASK_NAMES:
        assert setup.marker_path(name).exists()


@pytest.mark.usefixtures("stheno")
def test_registration_points_to_private_runtime_and_fixed_versions() -> None:
    scripts = pathlib.Path("/private/runtime")
    desired = setup._desired_tasks(*_LAUNCH, scripts / "pythonw.exe")
    for definition in desired.values():
        assert definition["Execute"] == str(scripts / "pythonw.exe")
        assert definition["RestartCount"] == 3
        assert definition["LogonTriggers"] == 1
    assert desired["DesktopCommanderBridge"]["Arguments"] == (
        "-m pytools.desktop_commander_mcp bridge --node node.exe --supergateway supergateway.js "
        "--desktop-commander desktop-commander.js"
    )
    assert desired["McpAuthProxy"]["Arguments"] == "-m pytools.desktop_commander_mcp proxy"


@pytest.mark.usefixtures("stheno")
def test_same_definitions_are_kept_and_running_tasks_are_not_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, _desired())
    outcome = setup.run()
    assert outcome.changed is False
    assert host.operations == []


@pytest.mark.usefixtures("stheno")
def test_tasks_stopped_by_update_are_left_to_common_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, _desired())
    _mark(setup.PROXY_TASK)
    outcome = setup.run()
    assert outcome.failure is None
    assert host.operations == []
    assert setup.marker_path(setup.PROXY_TASK).exists()
    assert not setup.marker_path(setup.BRIDGE_TASK).exists()


@pytest.mark.usefixtures("stheno")
def test_changed_version_reregisters_only_the_changed_task(monkeypatch: pytest.MonkeyPatch) -> None:
    current = _desired()
    current["DesktopCommanderBridge"]["Arguments"] = "-m pytools.desktop_commander_mcp bridge --node old-node.exe"
    host = _Host(monkeypatch, current)
    setup.run()
    assert host.operations == ["register DesktopCommanderBridge"]
    assert host.running == set(setup.TASK_NAMES)
    assert not setup.marker_path(setup.BRIDGE_TASK).exists()
    assert not setup.marker_path(setup.PROXY_TASK).exists()


@pytest.mark.usefixtures("stheno")
@pytest.mark.parametrize("enabled", [False, True])
def test_changed_stopped_task_keeps_enabled_state_without_start(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    current = _desired()
    current[setup.BRIDGE_TASK].update(RestartCount=1, Enabled=enabled)
    host = _Host(monkeypatch, current)
    host.running.remove(setup.BRIDGE_TASK)
    if not enabled:
        _mark(setup.BRIDGE_TASK)
    outcome = setup.run()
    assert outcome.failure is None
    assert host.tasks[setup.BRIDGE_TASK]["Enabled"] is enabled
    assert host.tasks[setup.BRIDGE_TASK]["RestartCount"] == 3
    assert host.running == {setup.PROXY_TASK}
    assert not setup.marker_path(setup.BRIDGE_TASK).exists()


@pytest.mark.usefixtures("stheno")
def test_foreign_task_is_not_stopped_or_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    current = _desired()
    current[setup.PROXY_TASK]["Arguments"] = "-m pytools.desktop_commander_mcp_other proxy"
    host = _Host(monkeypatch, current)
    outcome = setup.run()
    assert outcome.failure and setup.PROXY_TASK in outcome.failure
    assert host.operations == []


@pytest.mark.usefixtures("stheno")
def test_registration_failure_keeps_stop_marker_and_installs_other_task(monkeypatch: pytest.MonkeyPatch) -> None:
    current = _desired()
    del current[setup.PROXY_TASK]
    current[setup.BRIDGE_TASK]["RestartCount"] = 1
    host = _Host(monkeypatch, current)

    _mark(setup.BRIDGE_TASK)

    def register(name: str, definition: dict[str, object]) -> None:
        if name == setup.BRIDGE_TASK:
            raise OSError("Access is denied")
        host._register(name, definition)

    monkeypatch.setattr(setup, "_register", register)
    outcome = setup.run()
    assert outcome.failure and setup.BRIDGE_TASK in outcome.failure
    assert outcome.changed
    assert setup.PROXY_TASK in host.tasks
    for name in setup.TASK_NAMES:
        assert setup.marker_path(name).exists()


@pytest.mark.usefixtures("stheno")
def test_legacy_definitions_are_replaced_but_files_are_kept_for_common_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    legacy_action: dict[str, object] = {
        "Owned": True,
        "Enabled": True,
        "Actions": 1,
        "Execute": r"C:\Python313\pythonw.exe",
        "Arguments": r"C:\Users\ms\services\mcp-auth-proxy\run_bridge.pyw",
    }
    proxy_action = {**legacy_action, "Arguments": r"C:\Users\ms\services\mcp-auth-proxy\run_proxy.pyw"}
    host = _Host(monkeypatch, {setup.BRIDGE_TASK: legacy_action, setup.PROXY_TASK: proxy_action})
    monkeypatch.setattr(setup.pathlib.Path, "home", lambda: tmp_path)
    legacy = tmp_path / "services" / "mcp-auth-proxy"
    legacy.mkdir(parents=True)
    (legacy / "server.py").write_text("", encoding="utf-8")
    outcome = setup.run()
    assert outcome.changed is True
    assert host.operations == ["register DesktopCommanderBridge", "register McpAuthProxy"]
    assert host.running == set(setup.TASK_NAMES)
    assert host.tasks == _desired()
    assert (legacy / "server.py").is_file()


@pytest.mark.usefixtures("stheno")
def test_legacy_files_are_kept_until_new_tasks_listen(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _Host(monkeypatch, _desired())
    monkeypatch.setattr(setup.pathlib.Path, "home", lambda: tmp_path)
    legacy = tmp_path / "services" / "mcp-auth-proxy"
    legacy.mkdir(parents=True)
    setup.run()
    assert legacy.is_dir()


@pytest.mark.parametrize("missing", ["master_bearer", "cookie_secret"])
@pytest.mark.parametrize("existing", ["task", "legacy", "store", "other_secret"])
def test_migration_without_credentials_does_not_install_or_replace_secrets(
    monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path, missing: str, existing: str
) -> None:
    (stheno / "store.json").unlink()
    (stheno / missing).unlink()
    if existing != "other_secret":
        (stheno / ("master_bearer" if missing == "cookie_secret" else "cookie_secret")).unlink()
    if existing == "legacy":
        (pathlib.Path.home() / "services" / "mcp-auth-proxy").mkdir(parents=True)
    if existing == "store":
        (stheno / "store.json").write_text("{}", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in stheno.iterdir()}
    legacy = _desired()[setup.PROXY_TASK]
    legacy["Arguments"] = r"C:\Users\ms\services\mcp-auth-proxy\run_proxy.pyw"
    host = _Host(monkeypatch, {setup.PROXY_TASK: legacy} if existing == "task" else {})
    outcome = setup.run()
    assert outcome.failure is None
    assert not outcome.changed
    assert not host.operations
    assert missing in outcome.notices[0].message
    assert "update-dotfiles" in outcome.notices[0].message
    assert {path.name: path.read_bytes() for path in stheno.iterdir()} == before


@pytest.mark.parametrize("source", ["task", "legacy", "imported"])
@pytest.mark.parametrize("content", [None, " ", "{", "[]", '\ufeff{"access": {}}', '{"access": {},}'])
def test_unusable_store_blocks_migration(
    monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path, source: str, content: str | None
) -> None:
    store = stheno / "store.json"
    if content is None:
        store.unlink()
    else:
        store.write_text(content, encoding="utf-8")
    if source == "legacy":
        (pathlib.Path.home() / "services" / "mcp-auth-proxy").mkdir(parents=True)
    legacy = _desired()[setup.PROXY_TASK]
    legacy["Arguments"] = r"C:\Users\ms\services\mcp-auth-proxy\run_proxy.pyw"
    host = _Host(monkeypatch, {setup.PROXY_TASK: legacy} if source == "task" else {})
    outcome = setup.run()
    assert not host.operations
    assert not outcome.changed
    assert "store.json" in outcome.notices[0].message
    assert "復元" in outcome.notices[0].message
    assert (store.read_text(encoding="utf-8") if store.exists() else None) == content


def test_managed_host_allows_intentional_revocation(monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path) -> None:
    (stheno / "store.json").unlink()
    (stheno / "master_bearer").unlink()
    host = _Host(monkeypatch, _desired())
    outcome = setup.run()
    assert not outcome.notices
    assert outcome.failure is None
    assert not host.operations


@pytest.mark.parametrize("missing", ["public_host", "owner_code"])
def test_missing_settings_skip_installation_with_guidance(
    monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path, missing: str
) -> None:
    monkeypatch.setattr(setup, "_prerequisites", _REAL_PREREQUISITES)
    (stheno / missing).write_text("  \n", encoding="utf-8")
    host = _Host(monkeypatch, {})
    outcome = setup.run()
    assert outcome.failure is None
    assert outcome.changed is False
    assert host.operations == []
    assert len(outcome.notices) == 1
    assert missing in outcome.notices[0].message
    assert "tailscale funnel --bg 8020" in outcome.notices[0].message


def test_other_host_removes_only_tasks_registered_by_dotfiles(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(setup.host_roles.socket, "gethostname", lambda: "euryale")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    desired = _desired()
    host = _Host(
        monkeypatch,
        {"DesktopCommanderBridge": desired["DesktopCommanderBridge"], "McpAuthProxy": {"Arguments": "other-proxy.py"}},
    )
    outcome = setup.run()
    assert outcome.changed is True
    assert host.operations[0] == "stop DesktopCommanderBridge"
    assert host.running == {setup.PROXY_TASK}
    assert not setup.marker_path(setup.BRIDGE_TASK).exists()
    assert [operation for operation in host.operations[1:] if "Unregister-ScheduledTask" in operation] == [
        "Unregister-ScheduledTask -TaskName 'DesktopCommanderBridge' -TaskPath '\\' -Confirm:$false"
    ]


@pytest.mark.usefixtures("stheno")
@pytest.mark.parametrize("remove", [True, False])
def test_collect_failure_preserves_task_changes(monkeypatch: pytest.MonkeyPatch, remove: bool) -> None:
    if remove:
        monkeypatch.setattr(setup.host_roles.socket, "gethostname", lambda: "euryale")
        setup.desktop_commander_runtime.runtime_root().mkdir(parents=True, exist_ok=True)
    host = _Host(monkeypatch, _desired() if remove else {})

    def fail_collect(_path: pathlib.Path | None) -> None:
        raise OSError("collect failed")

    monkeypatch.setattr(setup.desktop_commander_runtime, "collect", fail_collect)
    outcome = setup.run()
    assert host.operations
    assert outcome.changed and outcome.failure == "collect failed"


def test_other_host_without_tasks_does_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(setup.host_roles.socket, "gethostname", lambda: "euryale")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    host = _Host(monkeypatch, {})
    _mark(setup.PROXY_TASK)
    _mark("desktop-commander-mcp")
    outcome = setup.run()
    assert not setup.marker_path(setup.PROXY_TASK).exists()
    assert not setup.marker_path("desktop-commander-mcp").exists()
    assert outcome.changed is False
    assert host.operations == []


@pytest.mark.usefixtures("stheno")
def test_registration_failure_is_reported_as_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _Host(monkeypatch, {})

    def denied(name: str, definition: dict[str, object]) -> None:
        raise OSError(f"タスク{name}を登録できない: Access is denied")

    monkeypatch.setattr(setup, "_register", denied)
    outcome = setup.run()
    assert outcome.failure is not None
    assert "Access is denied" in outcome.failure
    assert outcome.next_action is not None


def test_read_tasks_compares_every_definition_field(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts: list[str] = []

    def powershell(body: str, failure: str) -> str:
        del failure
        scripts.append(body)
        item = {"Name": "McpAuthProxy", **_desired()["McpAuthProxy"]}
        return json.dumps(item)

    monkeypatch.setattr(setup, "_run_powershell", powershell)
    tasks = setup._read_tasks()
    assert tasks == {"McpAuthProxy": _desired()["McpAuthProxy"]}
    for key in _desired()["McpAuthProxy"]:
        assert f"{key} = " in scripts[0]


@pytest.mark.parametrize("bins", [{"desktop-commander": "dist/index.js", "setup": "dist/setup.js"}, "dist/index.js"])
def test_entry_resolves_command_from_package_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, bins: object
) -> None:
    package = tmp_path / "node_modules" / "@wonderwhy-er" / "desktop-commander"
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "index.js").write_text("", encoding="utf-8")
    (package / "package.json").write_text(json.dumps({"bin": bins}), encoding="utf-8")
    monkeypatch.setattr(setup, "_mise_output", lambda _mise, arguments: str(tmp_path) if arguments[0] == "where" else None)
    entry = setup._entry(
        tmp_path / "mise", "npm:@wonderwhy-er/desktop-commander", "@wonderwhy-er/desktop-commander", "desktop-commander"
    )
    assert entry == package / "dist" / "index.js"


def test_powershell_helper_shares_task_names_and_marker() -> None:
    helper = (_ROOT / "libexec" / "desktop_commander_mcp.ps1").read_text(encoding="utf-8-sig")
    assert "$DesktopCommanderMcpTaskNames = @('DesktopCommanderBridge', 'McpAuthProxy')" in helper
    assert setup.TASK_NAMES == ("DesktopCommanderBridge", "McpAuthProxy")
    for name in setup.TASK_NAMES:
        assert setup.marker_path(name).parts[-3:] == ("dotfiles", "update-stopped", name)


def test_arguments_are_quoted_for_windows_paths_with_spaces() -> None:
    definition = setup._definition(pathlib.Path("pytools/Scripts/pythonw.exe"), ["--node", r"C:\Program Files\nodejs\node.exe"])
    assert definition["Arguments"] == subprocess.list2cmdline(["--node", r"C:\Program Files\nodejs\node.exe"])
    assert '"C:\\Program Files\\nodejs\\node.exe"' in str(definition["Arguments"])


@pytest.mark.usefixtures("stheno")
def test_stopped_shared_bridge_keeps_mise_until_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, _desired())
    host.running.clear()
    monkeypatch.setattr(setup.desktop_commander_runtime, "uses_shared_tools", lambda: False)
    assert setup.needs_shared_tools()
    python = setup.desktop_commander_runtime.runtime_root() / ("a" * 20) / "pythonw.exe"
    host.tasks = setup._desired_tasks(*_LAUNCH, python)
    assert not setup.needs_shared_tools()
    assert all(setup._managed(name, item) for name, item in host.tasks.items())
    host.tasks[setup.PROXY_TASK]["Execute"] = str(python.parent.parent / "other/pythonw.exe")
    assert not setup._managed(setup.PROXY_TASK, host.tasks[setup.PROXY_TASK])


def test_other_user_is_not_managed(monkeypatch: pytest.MonkeyPatch, stheno: pathlib.Path) -> None:
    tasks = _desired()
    for item in tasks.values():
        item["Owned"] = False
    host = _Host(monkeypatch, tasks)
    assert setup.run().failure
    assert not setup._ensure_absent([])
    assert not host.operations

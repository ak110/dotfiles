import json
import pathlib
import subprocess

import pytest

from pytools._internal import setup_desktop_commander_mcp as setup

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_REAL_PREREQUISITES = setup._prerequisites  # pylint: disable=protected-access
_LAUNCH = (pathlib.Path("node.exe"), pathlib.Path("supergateway.js"), pathlib.Path("desktop-commander.js"))


class _Host:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tasks: dict[str, dict[str, object]]) -> None:
        self.tasks = tasks
        self.operations: list[str] = []
        monkeypatch.setattr(setup, "_read_tasks", lambda: {name: dict(item) for name, item in self.tasks.items()})
        monkeypatch.setattr(setup, "_register", self._register)
        monkeypatch.setattr(setup, "_invoke", self._invoke)
        monkeypatch.setattr(setup, "_run_powershell", self._run_powershell)

    def _register(self, name: str, definition: dict[str, object]) -> None:
        self.operations.append(f"register {name}")
        self.tasks[name] = dict(definition)

    def _invoke(self, command: str) -> str:
        if command == "Invoke-DesktopCommanderMcpStop":
            self.operations.append("stop")
            return ""
        assert "Invoke-DesktopCommanderMcpStart" in command
        self.operations.append("start")
        setup.marker_path().unlink()
        return json.dumps(sorted(self.tasks))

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
    monkeypatch.setenv("MCP_PROXY_CONF", str(conf))
    monkeypatch.setattr(setup, "_prerequisites", lambda: _LAUNCH)
    monkeypatch.setattr(setup, "_wait_ready", lambda: None)
    monkeypatch.setattr(setup, "_listening", lambda: True)
    return conf


def _desired() -> dict[str, dict[str, object]]:
    return setup._desired_tasks(*_LAUNCH)  # pylint: disable=protected-access


@pytest.mark.usefixtures("stheno")
def test_new_host_registers_both_tasks_and_starts_them(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, {})
    outcome = setup.run()
    assert outcome.failure is None
    assert outcome.changed is True
    assert host.operations == ["stop", "register DesktopCommanderBridge", "register McpAuthProxy", "start"]
    assert not setup.marker_path().exists()


@pytest.mark.usefixtures("stheno")
def test_registration_points_to_pytools_venv_and_fixed_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    scripts = pathlib.Path("/uv/tools/pytools/Scripts")
    monkeypatch.setattr(setup.sys, "executable", str(scripts / "python.exe"))
    desired = _desired()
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
def test_tasks_stopped_by_bootstrap_are_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, _desired())
    setup.marker_path().parent.mkdir(parents=True)
    setup.marker_path().touch()
    outcome = setup.run()
    assert outcome.failure is None
    assert host.operations == ["start"]
    assert not setup.marker_path().exists()


@pytest.mark.usefixtures("stheno")
def test_changed_version_reregisters_only_the_changed_task(monkeypatch: pytest.MonkeyPatch) -> None:
    current = _desired()
    current["DesktopCommanderBridge"]["Arguments"] = "-m pytools.desktop_commander_mcp bridge --node old-node.exe"
    host = _Host(monkeypatch, current)
    setup.run()
    assert host.operations == ["stop", "register DesktopCommanderBridge", "start"]


@pytest.mark.usefixtures("stheno")
def test_legacy_definitions_are_replaced_and_legacy_files_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    legacy_action: dict[str, object] = {
        "Execute": r"C:\Python313\pythonw.exe",
        "Arguments": r"C:\Users\ms\services\mcp-auth-proxy\run_bridge.pyw",
    }
    host = _Host(monkeypatch, {name: legacy_action for name in setup.TASK_NAMES})
    monkeypatch.setattr(setup.pathlib.Path, "home", lambda: tmp_path)
    legacy = tmp_path / "services" / "mcp-auth-proxy"
    legacy.mkdir(parents=True)
    (legacy / "server.py").write_text("", encoding="utf-8")
    outcome = setup.run()
    assert outcome.changed is True
    assert host.operations[0] == "stop"
    assert not legacy.exists()


@pytest.mark.usefixtures("stheno")
def test_legacy_files_are_kept_until_new_tasks_listen(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _Host(monkeypatch, _desired())
    monkeypatch.setattr(setup.pathlib.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup, "_listening", lambda: False)
    legacy = tmp_path / "services" / "mcp-auth-proxy"
    legacy.mkdir(parents=True)
    setup.run()
    assert legacy.is_dir()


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
    assert host.operations[0] == "stop"
    assert [operation for operation in host.operations[1:] if "Unregister-ScheduledTask" in operation] == [
        "Unregister-ScheduledTask -TaskName 'DesktopCommanderBridge' -TaskPath '\\' -Confirm:$false"
    ]


def test_other_host_without_tasks_does_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(setup.host_roles.socket, "gethostname", lambda: "euryale")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    host = _Host(monkeypatch, {})
    outcome = setup.run()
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
    tasks = setup._read_tasks()  # pylint: disable=protected-access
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
    entry = setup._entry(  # pylint: disable=protected-access
        tmp_path / "mise", "npm:@wonderwhy-er/desktop-commander", "@wonderwhy-er/desktop-commander", "desktop-commander"
    )
    assert entry == package / "dist" / "index.js"


def test_powershell_helper_shares_task_names_and_marker() -> None:
    helper = (_ROOT / "libexec" / "desktop_commander_mcp.ps1").read_text(encoding="utf-8-sig")
    assert "$DesktopCommanderMcpTaskNames = @('DesktopCommanderBridge', 'McpAuthProxy')" in helper
    assert setup.TASK_NAMES == ("DesktopCommanderBridge", "McpAuthProxy")
    assert "Join-Path $env:LOCALAPPDATA 'dotfiles\\update-stopped\\desktop-commander-mcp'" in helper
    assert setup.marker_path().parts[-3:] == ("dotfiles", "update-stopped", "desktop-commander-mcp")


def test_arguments_are_quoted_for_windows_paths_with_spaces() -> None:
    definition = setup._definition(  # pylint: disable=protected-access
        pathlib.Path("pythonw.exe"), ["--node", r"C:\Program Files\nodejs\node.exe"]
    )
    assert definition["Arguments"] == subprocess.list2cmdline(["--node", r"C:\Program Files\nodejs\node.exe"])
    assert '"C:\\Program Files\\nodejs\\node.exe"' in str(definition["Arguments"])

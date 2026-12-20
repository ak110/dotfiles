r"""DesktopCommanderBridgeとMcpAuthProxyの導入（Windows / 役割desktop_commander_mcpのホストのみ）。  pyfltr: allow-comment

稼働中のプロセスはそのまま、次の起動先だけを準備した版へ更新する。
新規登録したタスクは共通の再開へ渡す。無効設定と以前の停止の目印を保つ。
役割を外したときだけ管理対象を停止し登録を消す。
"""

import base64
import json
import logging
import os
import pathlib
import re
import subprocess

from pytools._internal import (
    common,
    desktop_commander_runtime,
    host_roles,
    log_format,
    post_apply_outcome,
    setup_mise_binary,
    setup_mise_common,
)
from pytools.desktop_commander_mcp import _launch

logger = logging.getLogger(__name__)

_TAG = "desktop-commander-mcp"
BRIDGE_TASK = "DesktopCommanderBridge"
PROXY_TASK = "McpAuthProxy"
TASK_NAMES = (BRIDGE_TASK, PROXY_TASK)
MODULE = "pytools.desktop_commander_mcp"
# ユーザーだけが用意できる設定。トークン類（master_bearer・cookie_secret）はproxyが初回に生成する。  pyfltr: allow-comment
REQUIRED_SETTINGS = ("public_host", "owner_code")
_MIGRATION_SECRETS = ("master_bearer", "cookie_secret")
_NEXT_ACTION = "問題を解消した後に`update-dotfiles`を再実行する。"


def marker_path(name: str) -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "update-stopped" / name


def run() -> post_apply_outcome.PostApplyOutcome:
    try:
        if not host_roles.has_role(host_roles.DESKTOP_COMMANDER_MCP):
            if desktop_commander_runtime.runtime_root().is_dir():
                with desktop_commander_runtime.update_lock():
                    removed = _ensure_absent()
                    desktop_commander_runtime.collect(None)
            else:
                removed = _ensure_absent()
            return post_apply_outcome.PostApplyOutcome(changed=removed)
        launch = _prerequisites()
        if isinstance(launch, str):
            return post_apply_outcome.PostApplyOutcome(notices=(post_apply_outcome.PostApplyNotice(launch),))
        with desktop_commander_runtime.update_lock():
            current = _read_tasks()
            notice = _migration_notice(current)
            if notice:
                return post_apply_outcome.PostApplyOutcome(notices=(post_apply_outcome.PostApplyNotice(notice),))
            pythonw, node, gateway, commander = desktop_commander_runtime.prepare(*launch)
            changed = _ensure_registered(current, _desired_tasks(node, gateway, commander, pythonw))
            desktop_commander_runtime.collect(pythonw)
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(failure=str(error), next_action=_NEXT_ACTION)
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def _prerequisites() -> str | tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    directory = _launch.conf_dir()
    missing = [name for name in REQUIRED_SETTINGS if not _has_content(directory / name)]
    if missing:
        return (
            f"{', '.join(missing)} が {directory} にないため、DesktopCommanderBridge・McpAuthProxyの導入を見送った。"
            "公開ホスト名（`tailscale funnel --bg 8020`で公開した名前）をpublic_hostへ、"
            "承認画面で入力するパスワードをowner_codeへ書き、"
            "`update-dotfiles`を再実行する。手順はdocs/guide/desktop-commander-mcp.mdにある"
        )
    mise_bin = setup_mise_binary.find_mise_binary()
    if mise_bin is None:
        return (
            "miseが見つからないため、DesktopCommanderBridge・McpAuthProxyの導入を見送った。"
            "miseを導入して`update-dotfiles`を再実行する"
        )
    node = _mise_output(mise_bin, ["which", "node"])
    supergateway = _entry(mise_bin, "npm:supergateway", "supergateway", "supergateway")
    desktop_commander = _entry(
        mise_bin, "npm:@wonderwhy-er/desktop-commander", "@wonderwhy-er/desktop-commander", "desktop-commander"
    )
    if node is None or supergateway is None or desktop_commander is None:
        return (
            "node、supergateway、desktop-commanderのいずれかをmiseが導入していないため、"
            "DesktopCommanderBridge・McpAuthProxyの導入を見送った。`mise install`の失敗を確かめて`update-dotfiles`を再実行する"
        )
    return pathlib.Path(node), supergateway, desktop_commander


def _migration_notice(current: dict[str, dict[str, object]]) -> str | None:
    directory = _launch.conf_dir()
    legacy = (pathlib.Path.home() / "services" / "mcp-auth-proxy").exists() or any(
        _legacy(name, task) for name, task in current.items()
    )
    # 管理済みのホストでは、明示的に失効させたトークンの再生成を妨げない。  pyfltr: allow-comment
    imported = PROXY_TASK not in current and any((directory / name).exists() for name in (*_MIGRATION_SECRETS, "store.json"))
    if not legacy and not imported:
        return None
    missing = [name for name in _MIGRATION_SECRETS if not _has_content(directory / name)]
    try:
        store = json.loads((directory / "store.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        store = None
    if not isinstance(store, dict):
        missing.append("store.json")
    if not missing:
        return None
    return (
        f"{directory} の {', '.join(missing)} がないか、内容を正しく読み取れないため、"
        "DesktopCommanderBridge・McpAuthProxyの移行を見送った。"
        "移行元またはバックアップから元の資格情報を復元し、`update-dotfiles`を再実行する"
    )


def _has_content(path: pathlib.Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError, UnicodeError:
        return False


def _mise_output(mise_bin: pathlib.Path, arguments: list[str]) -> str | None:
    result = setup_mise_common.run_mise(mise_bin, arguments, cwd=pathlib.Path.home())
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _entry(mise_bin: pathlib.Path, tool: str, package: str, command: str) -> pathlib.Path | None:
    install = _mise_output(mise_bin, ["where", tool])
    if install is None:
        return None
    manifest = pathlib.Path(install) / "node_modules" / package / "package.json"
    try:
        bins = json.loads(manifest.read_text(encoding="utf-8"))["bin"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    relative = bins.get(command) if isinstance(bins, dict) else bins
    if not isinstance(relative, str):
        return None
    entry = manifest.parent / relative
    return entry if entry.is_file() else None


def _desired_tasks(
    node: pathlib.Path, supergateway: pathlib.Path, desktop_commander: pathlib.Path, pythonw: pathlib.Path
) -> dict[str, dict[str, object]]:
    bridge = ["-m", MODULE, "bridge", "--node", str(node), "--supergateway", str(supergateway)]
    bridge += ["--desktop-commander", str(desktop_commander)]
    return {
        BRIDGE_TASK: _definition(pythonw, bridge),
        PROXY_TASK: _definition(pythonw, ["-m", MODULE, "proxy"]),
    }


def _definition(pythonw: pathlib.Path, arguments: list[str]) -> dict[str, object]:
    """タスクの定義のうち、本工程が決めて比べる値。`_read_tasks`が同じ形で読む。  pyfltr: allow-comment"""
    return {
        "Owned": True,
        "Enabled": True,
        "Execute": str(pythonw),
        "Arguments": subprocess.list2cmdline(arguments),
        "Actions": 1,
        "Triggers": 1,
        "LogonTriggers": 1,
        "RestartCount": 3,
        "RestartInterval": "PT1M",
        "ExecutionTimeLimit": "PT0S",
        "DisallowStartIfOnBatteries": False,
        "StopIfGoingOnBatteries": False,
        "LogonType": "Interactive",
        "RunLevel": "Limited",
    }


def _ensure_registered(current: dict[str, dict[str, object]], desired: dict[str, dict[str, object]]) -> bool:
    changed = False
    errors: list[str] = []
    for name in TASK_NAMES:
        try:
            changed |= _ensure_task(name, current.get(name), desired[name])
        except OSError as error:
            errors.append(f"{name}: {error}")
    if errors:
        raise OSError("; ".join(errors))
    return changed


def _ensure_task(name: str, current: dict[str, object] | None, desired: dict[str, object]) -> bool:
    marker = marker_path(name)
    if current is not None:
        if not _managed(name, current) and not _legacy(name, current):
            raise OSError("同名の別のタスクがあるため登録を見送った")
        if not current["Enabled"]:
            desired = {**desired, "Enabled": False}
            marker.unlink(missing_ok=True)
        if current == desired:
            return False
    if current is None:
        marker.parent.mkdir(parents=True, exist_ok=True)
    _register(name, desired)
    if current is None:
        marker.touch()
    logger.info(log_format.format_status(_TAG, f"タスクを登録: {name}"))
    return True


def needs_shared_tools() -> bool:
    if desktop_commander_runtime.uses_shared_tools():
        return True
    if not host_roles.has_role(host_roles.DESKTOP_COMMANDER_MCP):
        return False
    try:
        bridge = _read_tasks().get(BRIDGE_TASK)
    except OSError:
        return True
    return bridge is not None and not _private_python(str(bridge.get("Execute")))


def _private_python(execute: str) -> bool:
    path = pathlib.Path(execute)
    return (
        path.parent.parent == desktop_commander_runtime.runtime_root()
        and re.fullmatch("[0-9a-f]{20}", path.parent.name) is not None
        and path.name.lower() == "pythonw.exe"
    )


def _managed(name: str, item: dict[str, object]) -> bool:
    role = "bridge" if name == BRIDGE_TASK else "proxy"
    return (
        item.get("Owned") is True
        and item.get("Actions") == 1
        and (
            pathlib.PureWindowsPath(str(item.get("Execute"))).match("pytools/Scripts/pythonw.exe")
            or _private_python(str(item.get("Execute")))
        )
        and str(item.get("Arguments")).split()[:3] == ["-m", MODULE, role]
    )


def _legacy(name: str, item: dict[str, object]) -> bool:
    script = "run_bridge.pyw" if name == BRIDGE_TASK else "run_proxy.pyw"
    return (
        item.get("Owned") is True
        and item.get("Actions") == 1
        and pathlib.PureWindowsPath(str(item.get("Execute"))).name.lower() == "pythonw.exe"
        and pathlib.PureWindowsPath(str(item.get("Arguments")).strip('"')).match(f"services/mcp-auth-proxy/{script}")
    )


def _stop(name: str) -> None:
    _invoke(f"$DesktopCommanderMcpTaskNames = @('{name}'); Invoke-DesktopCommanderMcpStop")


def _read_tasks() -> dict[str, dict[str, object]]:
    names = ", ".join(f"'{name}'" for name in TASK_NAMES)
    script = f"""
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$tasks = @{{}}
Get-ScheduledTask -ErrorAction Stop | Where-Object {{ $_.TaskPath -eq '\\' }} | ForEach-Object {{
    $tasks[$_.TaskName] = $_
}}
$items = @(foreach ($name in @({names})) {{
    $task = $tasks[$name]
    if (-not $task) {{ continue }}
    $action = @($task.Actions)[0]
    [pscustomobject]@{{
        Name = $name
        Owned = $task.Principal.UserId -in @($identity.Name, $identity.User.Value, $env:USERNAME)
        Enabled = [bool]$task.Settings.Enabled
        Execute = [string]$action.Execute
        Arguments = [string]$action.Arguments
        Actions = @($task.Actions).Count
        Triggers = @($task.Triggers).Count
        LogonTriggers = @($task.Triggers | Where-Object {{ $_.CimClass.CimClassName -eq 'MSFT_TaskLogonTrigger' }}).Count
        RestartCount = [int]$task.Settings.RestartCount
        RestartInterval = [string]$task.Settings.RestartInterval
        ExecutionTimeLimit = [string]$task.Settings.ExecutionTimeLimit
        DisallowStartIfOnBatteries = [bool]$task.Settings.DisallowStartIfOnBatteries
        StopIfGoingOnBatteries = [bool]$task.Settings.StopIfGoingOnBatteries
        LogonType = [string]$task.Principal.LogonType
        RunLevel = [string]$task.Principal.RunLevel
    }}
}})
ConvertTo-Json -InputObject $items -Compress
"""
    stdout = _run_powershell(script, "タスクの定義を読めない")
    try:
        items = json.loads(stdout or "[]")
    except ValueError as error:
        raise OSError(f"タスクの定義を解釈できない: {error}: {stdout.strip()}") from error
    if isinstance(items, dict):
        items = [items]
    return {str(item.pop("Name")): item for item in items}


def _register(name: str, definition: dict[str, object]) -> None:
    execute = _ps_escape(str(definition["Execute"]))
    arguments = _ps_escape(str(definition["Arguments"]))
    script = f"""
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$action = New-ScheduledTaskAction -Execute '{execute}' -Argument '{arguments}'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$settings.Enabled = ${str(definition["Enabled"]).lower()}
Register-ScheduledTask -TaskName '{name}' -TaskPath '\\' -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null
"""
    _run_powershell(script, f"タスク{name}を登録できない")


def _ensure_absent() -> bool:
    for name in (*TASK_NAMES, "desktop-commander-mcp"):
        marker_path(name).unlink(missing_ok=True)
    current = _read_tasks()
    removed = False
    errors: list[str] = []
    for name, item in current.items():
        if not _managed(name, item):
            continue
        try:
            _unregister(name)
            removed = True
            logger.info(log_format.format_status(_TAG, f"対象外ホストのためタスクを削除: {name}"))
        except OSError as error:
            errors.append(f"{name}: {error}")
    if errors:
        raise OSError("; ".join(errors))
    return removed


def _unregister(name: str) -> None:
    try:
        _stop(name)
    finally:
        marker_path(name).unlink(missing_ok=True)
    _run_powershell(f"Unregister-ScheduledTask -TaskName '{name}' -TaskPath '\\' -Confirm:$false", f"タスク{name}を消せない")


def _invoke(command: str) -> str:
    root = common.find_dotfiles_root()
    if root is None:
        raise OSError("dotfilesの作業ツリーが見つからないため、タスクを停止・起動できない")
    helper = root / "libexec" / "desktop_commander_mcp.ps1"
    return _run_powershell(f". '{_ps_escape(str(helper))}'\n{command}", f"{command}に失敗")


def _run_powershell(body: str, failure: str) -> str:
    script = (
        "$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + body
    )
    result = common.run_subprocess(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16le")).decode("ascii"),
        ],
        timeout=60.0,
        tag=_TAG,
    )
    if result is None or result.returncode != 0:
        raise OSError(f"{failure}: {common.format_cli_error(result)}")
    return result.stdout


def _ps_escape(value: str) -> str:
    return value.replace("'", "''")

r"""DesktopCommanderBridgeとMcpAuthProxyの導入（Windows / 役割desktop_commander_mcpのホストのみ）。  pyfltr: allow-comment

役割を持つホストでは、ログオン時に起動して失敗時に再起動する2つのタスクを登録し、
`pythonw.exe -m pytools.desktop_commander_mcp <bridge|proxy>`（pytoolsのuv tool venv）を起動させる。
bridgeへ渡すnodeとsupergateway・desktop-commanderの入口は、miseがlockの版で導入したものを登録時に解決して引数へ書く。
版が変わると定義が変わるため、登録し直して再起動する。

update-dotfilesの間の停止と再開は`libexec/desktop_commander_mcp.ps1`が持つ。
bootstrapがタスクを止めると目印のファイル（`%LOCALAPPDATA%\dotfiles\update-stopped\desktop-commander-mcp`）を残し、
本工程がmiseの更新を含む他の工程の後に起動し直す。
本工程まで進まなかった回は、更新を終える各層の共通の再開（`libexec/update_stopped.ps1`）が起動し直す。
役割を持たないホストでは、本工程が登録したタスクを消す。
"""

import base64
import json
import logging
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time

from pytools._internal import common, host_roles, log_format, post_apply_outcome, setup_mise_binary, setup_mise_common
from pytools.desktop_commander_mcp import _launch

logger = logging.getLogger(__name__)

_TAG = "desktop-commander-mcp"
BRIDGE_TASK = "DesktopCommanderBridge"
PROXY_TASK = "McpAuthProxy"
TASK_NAMES = (BRIDGE_TASK, PROXY_TASK)
MODULE = "pytools.desktop_commander_mcp"
# ユーザーだけが用意できる設定。トークン類（master_bearer・cookie_secret）はproxyが初回に生成する。  pyfltr: allow-comment
REQUIRED_SETTINGS = ("public_host", "owner_code")
_READY_TIMEOUT_SEC = 60.0
_NEXT_ACTION = "問題を解消した後に`update-dotfiles`を再実行する。"


def marker_path() -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "update-stopped" / "desktop-commander-mcp"


def run() -> post_apply_outcome.PostApplyOutcome:
    try:
        if not host_roles.has_role(host_roles.DESKTOP_COMMANDER_MCP):
            removed = _ensure_absent()
            # bootstrapが止めた、本工程の登録でないタスクは元どおり起動する。  pyfltr: allow-comment
            _start_stopped()
            return post_apply_outcome.PostApplyOutcome(changed=removed)
        launch = _prerequisites()
        if isinstance(launch, str):
            _start_stopped()
            return post_apply_outcome.PostApplyOutcome(notices=(post_apply_outcome.PostApplyNotice(launch),))
        changed = _ensure_registered(_desired_tasks(*launch))
        started = _start_stopped()
        if started:
            _wait_ready()
        legacy_removed = _remove_legacy()
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(failure=str(error), next_action=_NEXT_ACTION)
    return post_apply_outcome.PostApplyOutcome(changed=changed or legacy_removed)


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


def _has_content(path: pathlib.Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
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
    node: pathlib.Path, supergateway: pathlib.Path, desktop_commander: pathlib.Path
) -> dict[str, dict[str, object]]:
    pythonw = pathlib.Path(sys.executable).with_name("pythonw.exe")
    bridge = ["-m", MODULE, "bridge", "--node", str(node), "--supergateway", str(supergateway)]
    bridge += ["--desktop-commander", str(desktop_commander)]
    return {
        BRIDGE_TASK: _definition(pythonw, bridge),
        PROXY_TASK: _definition(pythonw, ["-m", MODULE, "proxy"]),
    }


def _definition(pythonw: pathlib.Path, arguments: list[str]) -> dict[str, object]:
    """タスクの定義のうち、本工程が決めて比べる値。`_read_tasks`が同じ形で読む。  pyfltr: allow-comment"""
    return {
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


def _ensure_registered(desired: dict[str, dict[str, object]]) -> bool:
    current = _read_tasks()
    changed = [name for name in TASK_NAMES if current.get(name) != desired[name]]
    if not changed:
        return False
    # 動いている旧定義のプロセスを止めてから登録し直し、新しい定義で起動させる。  pyfltr: allow-comment
    _invoke("Invoke-DesktopCommanderMcpStop")
    for name in changed:
        _register(name, desired[name])
        logger.info(log_format.format_status(_TAG, f"タスクを登録: {name}"))
    marker = marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return True


def _read_tasks() -> dict[str, dict[str, object]]:
    names = ", ".join(f"'{name}'" for name in TASK_NAMES)
    script = f"""
$items = @(foreach ($name in @({names})) {{
    $task = Get-ScheduledTask -TaskPath '\\' -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) {{ continue }}
    $action = @($task.Actions)[0]
    [pscustomobject]@{{
        Name = $name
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
Register-ScheduledTask -TaskName '{name}' -TaskPath '\\' -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null
"""
    _run_powershell(script, f"タスク{name}を登録できない")


def _ensure_absent() -> bool:
    current = _read_tasks()
    ours = [name for name, item in current.items() if MODULE in str(item.get("Arguments", ""))]
    if not ours:
        return False
    _invoke("Invoke-DesktopCommanderMcpStop")
    for name in ours:
        _run_powershell(
            f"Unregister-ScheduledTask -TaskName '{name}' -TaskPath '\\' -Confirm:$false", f"タスク{name}を消せない"
        )
        logger.info(log_format.format_status(_TAG, f"対象外ホストのためタスクを削除: {name}"))
    return True


def _start_stopped() -> bool:
    if not marker_path().exists():
        return False
    started = json.loads(_invoke("ConvertTo-Json -InputObject @(Invoke-DesktopCommanderMcpStart) -Compress") or "[]")
    for name in started:
        logger.info(log_format.format_status(_TAG, f"タスクを起動: {name}"))
    return bool(started)


def _wait_ready() -> None:
    deadline = time.monotonic() + _READY_TIMEOUT_SEC
    while not _listening():
        if time.monotonic() >= deadline:
            raise OSError(
                f"起動から{_READY_TIMEOUT_SEC:.0f}秒たっても127.0.0.1の{_launch.BRIDGE_PORT}と{_launch.PROXY_PORT}で待ち受けていない。"
                f"{_launch.conf_dir()}のbridge.logとproxy.logで原因を確かめる"
            )
        time.sleep(1.0)


def _listening() -> bool:
    for port in (_launch.BRIDGE_PORT, _launch.PROXY_PORT):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                pass
        except OSError:
            return False
    return True


def _remove_legacy() -> bool:
    legacy = pathlib.Path.home() / "services" / "mcp-auth-proxy"
    if not legacy.is_dir() or not _listening():
        return False
    shutil.rmtree(legacy)
    logger.info(log_format.format_status(_TAG, f"新しい登録で動くことを確かめたため旧配置を削除: {legacy}"))
    return True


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

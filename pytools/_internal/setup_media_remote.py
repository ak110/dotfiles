r"""役割media_remoteのホストでは、再導入しない回に配置に続けてmedia-remoteを停止してから起動する。
これはハングして応答しなくなったmedia-remoteを回復する対症療法であり、ハングの原因は未特定である。
pyfltr: allow-comment(判断の理由)
"""

import datetime
import json
import logging
import os
import pathlib
import re
import uuid

from agent_toolkit._common import process_tree
lazy import filelock
lazy import psutil

from pytools._internal import common, host_roles, log_format, post_apply_outcome, windows_shortcut
from pytools._internal.windows_shortcut import ps_escape

logger = logging.getLogger(__name__)

LNK_NAME = "dotfiles-media-remote.lnk"
WSCRIPT_PATH = r"C:\Windows\System32\wscript.exe"
_TEMP_TASK_PREFIX = "dotfiles-media-remote-"
_TEMP_TASK_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
_TEMP_TASK_NAME = re.compile(rf"{re.escape(_TEMP_TASK_PREFIX)}(?P<started>\d{{8}}T\d{{6}}Z)-[0-9a-f]{{32}}")
_LEGACY_TEMP_TASK_NAME = re.compile(rf"{re.escape(_TEMP_TASK_PREFIX)}[0-9a-f]{{32}}")
_STALE_TASK_AGE = datetime.timedelta(minutes=10)
_REMOVABLE_TASK_STATES = frozenset({"Ready", "Disabled"})

STOPPED_MARKER_NAME = "media-remote"
REINSTALL_ENV = "DOTFILES_PYTOOLS_REINSTALL"

_STOP_TIMEOUT_SEC = 5.0


def run() -> post_apply_outcome.PostApplyOutcome:
    startup_dir = _startup_dir()
    if not startup_dir.is_dir():
        logger.info(
            log_format.format_status(
                "media-remote",
                f"スタートアップ未存在: {startup_dir}。このWindowsフォルダーが無い環境では対応不要",
            ),
        )
        return post_apply_outcome.PostApplyOutcome()
    lnk = startup_dir / LNK_NAME
    vbs = _vbs_path()
    changed = False

    try:
        if not host_roles.has_role(host_roles.MEDIA_REMOTE):
            for path in (lnk, vbs):
                if not path.is_file():
                    continue
                try:
                    path.unlink()
                except OSError as error:
                    raise OSError(f"{path} の削除に失敗: {error}") from error
                changed = True
                logger.info(log_format.format_status("media-remote", f"対象外ホストのため削除: {path}"))
            return post_apply_outcome.PostApplyOutcome(changed=changed)

        exe = _find_media_remote_exe()
        if exe is None:
            logger.warning(
                log_format.format_status(
                    "media-remote",
                    "dotfiles-media-remote.exeが見つからないためスキップ。`update-dotfiles`を再実行してpytoolsを導入する",
                ),
                extra=log_format.SHOW,
            )
            return post_apply_outcome.PostApplyOutcome()
        changed = _ensure_vbs(vbs, exe)
        if windows_shortcut.ensure(
            lnk,
            WSCRIPT_PATH,
            tag="media-remote",
            arguments=_shortcut_arguments(vbs),
            working_directory=pathlib.Path.home(),
            window_style=7,
        ):
            logger.info(log_format.format_status("media-remote", f"ショートカット配置: {lnk}"))
            changed = True
        _restart(vbs, exe)
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(
            changed=changed,
            failure=str(error),
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def stopped_marker() -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "update-stopped" / STOPPED_MARKER_NAME


def _clear_stopped() -> None:
    stopped_marker().unlink(missing_ok=True)


def resume_stopped() -> bool:
    marker = stopped_marker()
    if not marker.exists():
        return False
    lock = marker.parent.with_name("media-remote-resume.lock")
    with filelock.FileLock(str(lock), timeout=60, preserve_lock_file=True):
        if not marker.exists():
            return False
        if not host_roles.has_role(host_roles.MEDIA_REMOTE):
            _clear_stopped()
            return False
        exe = _find_media_remote_exe()
        if exe is None:
            raise OSError("更新の間に止めたmedia-remoteを、dotfiles-media-remote.exeが見つからないため再開できない")
        _start(_vbs_path(), exe)
        _clear_stopped()
        return True


def _restart(vbs: pathlib.Path, exe: pathlib.Path) -> None:
    marker = stopped_marker()
    if marker.exists():
        logger.info(log_format.format_status("media-remote", "更新の間は止めたままにし、更新の終了時に再開する"))
        return
    if os.environ.get(REINSTALL_ENV) == "1":
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    _stop_running(exe)
    _start(vbs, exe)
    _clear_stopped()


def _stop_running(exe: pathlib.Path) -> None:
    targets: list[psutil.Process] = []

    for listed in psutil.process_iter():
        try:
            process = psutil.Process(listed.pid)
            info = process.as_dict(["exe", "cmdline"])
        except psutil.NoSuchProcess:
            continue
        if _is_media_remote(info, exe):
            targets.append(process)
    logger.info(log_format.format_status("media-remote", f"対症療法の停止対象プロセス: {len(targets)}件"))
    for process in targets:
        logger.info(log_format.format_status("media-remote", f"PID={process.pid} を停止"))
    if alive := process_tree.reclaim_processes(targets, timeout=_STOP_TIMEOUT_SEC):
        raise OSError(f"media-remote が停止しない: PID={', '.join(str(process.pid) for process in alive)}")


def _is_media_remote(info: dict[str, object], exe: pathlib.Path) -> bool:
    exe_text = str(exe).casefold()
    process_exe = info.get("exe")
    is_exe = isinstance(process_exe, str) and process_exe.casefold() == exe_text
    cmdline = info.get("cmdline")
    if not isinstance(cmdline, list) or not cmdline:
        return is_exe
    command, *arguments = (str(part).casefold() for part in cmdline)
    if is_exe:
        return arguments[:1] in ([], ["serve"])
    # 配布した実行ファイルは、自身のパスを第1引数にしてPythonを起動する。 pyfltr: allow-comment(外部制約)
    launches = ([exe_text], ["-m", "pytools.media_remote"])
    return pathlib.PureWindowsPath(command).name.startswith("python") and any(
        arguments[: len(launch) + 1] in (launch, [*launch, "serve"]) for launch in launches
    )


def _start(vbs: pathlib.Path, exe: pathlib.Path) -> None:
    if not vbs.is_file():
        raise OSError(f"常駐の起動に必要なVBSがありません: {vbs}")
    arguments = _shortcut_arguments(vbs)
    now = datetime.datetime.now(datetime.UTC)
    _cleanup_stale_tasks(now)
    task_name = _temp_task_name(now)
    # DETACHED_PROCESSだけではWindows OpenSSHの起動単位から独立せず、CIM起動ではSession0になる。
    # pyfltr: allow-comment(外部制約)
    script = rf"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$sessions = @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | ForEach-Object {{
    $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid
    if ($owner.Sid -eq $identity.User.Value -and $_.SessionId -gt 0) {{ $_.SessionId }}
}})
if (-not $sessions.Count) {{ throw '同じユーザーの対話セッションがありません。Windowsへログオンして再実行してください。' }}
function Get-MediaRemotePid {{
    Get-CimInstance Win32_Process -Filter "Name='dotfiles-media-remote.exe'" | Where-Object {{
        $_.ExecutablePath -eq '{ps_escape(str(exe))}' -and $_.SessionId -in $sessions -and
            $_.CommandLine -match '\s"?serve"?\s*$'
    }} | ForEach-Object {{
        $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid
        if ($owner.Sid -eq $identity.User.Value) {{ $_.ProcessId }}
    }}
}}
$previous = @()
$name = '{task_name}'
$registered = $false
try {{
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    do {{
        $running = @(Get-MediaRemotePid)
        if ($running | Where-Object {{ $_ -in $previous }}) {{ break }}
        $previous = $running
        if (-not $running.Count -and -not $registered) {{
            $action = New-ScheduledTaskAction -Execute '{ps_escape(WSCRIPT_PATH)}' -Argument '{ps_escape(arguments)}'
            $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
            $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
                -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
            Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings | Out-Null
            $registered = $true
            Start-ScheduledTask -TaskName $name
            $deadline = [DateTime]::UtcNow.AddSeconds(10)
        }}
        if ([DateTime]::UtcNow -ge $deadline) {{ throw '対話セッションでメディアリモコンの起動を確認できません。' }}
        Start-Sleep -Milliseconds 300
    }} while ($true)
}} finally {{
    if ($registered) {{ Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue }}
}}
"""
    logger.info(log_format.format_status("media-remote", "対話セッションでの稼働を確認し、未起動なら起動"))
    result = windows_shortcut.run_powershell(script, tag="media-remote", timeout=60.0)
    if result is None or result.returncode != 0:
        raise OSError(f"対話セッションでmedia-remoteを起動できない: {common.format_cli_error(result)}")


def _temp_task_name(now: datetime.datetime) -> str:
    return f"{_TEMP_TASK_PREFIX}{now.strftime(_TEMP_TASK_TIME_FORMAT)}-{uuid.uuid4().hex}"


def _is_stale_task(name: str, state: str, last_run: datetime.datetime | None, now: datetime.datetime) -> bool:
    if state not in _REMOVABLE_TASK_STATES:
        return False
    matched = _TEMP_TASK_NAME.fullmatch(name)
    if matched is not None:
        started = datetime.datetime.strptime(matched["started"], _TEMP_TASK_TIME_FORMAT).replace(tzinfo=datetime.UTC)
        return now - started > _STALE_TASK_AGE
    if _LEGACY_TEMP_TASK_NAME.fullmatch(name) is not None:
        return last_run is None or now - last_run > _STALE_TASK_AGE
    return False


def _list_temp_tasks() -> list[tuple[str, str, datetime.datetime | None]] | None:
    script = f"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$items = @(Get-ScheduledTask -TaskPath '\\' -TaskName '{_TEMP_TASK_PREFIX}*' -ErrorAction SilentlyContinue | ForEach-Object {{
    $info = Get-ScheduledTaskInfo -InputObject $_
    $lastRun = $null
    if ($info.LastRunTime.Year -gt 2000) {{ $lastRun = ([DateTimeOffset]$info.LastRunTime).ToUnixTimeSeconds() }}
    [pscustomobject]@{{ Name = $_.TaskName; State = [string]$_.State; LastRun = $lastRun }}
}})
ConvertTo-Json -InputObject $items -Compress
"""
    result = windows_shortcut.run_powershell(script, tag="media-remote", timeout=30.0)
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status("media-remote", f"一時タスクの残留を確認できない: {common.format_cli_error(result)}")
        )
        return None
    try:
        items = json.loads(result.stdout or "[]")
        if isinstance(items, dict):
            items = [items]
        tasks: list[tuple[str, str, datetime.datetime | None]] = []
        for item in items:
            last_run = item.get("LastRun")
            tasks.append(
                (
                    str(item["Name"]),
                    str(item["State"]),
                    None if last_run is None else datetime.datetime.fromtimestamp(int(last_run), datetime.UTC),
                )
            )
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        logger.warning(
            log_format.format_status("media-remote", f"一時タスクの一覧を解釈できない: {error}: {result.stdout.strip()}")
        )
        return None
    return tasks


def _cleanup_stale_tasks(now: datetime.datetime) -> None:
    tasks = _list_temp_tasks()
    if tasks is None:
        return
    stale = [name for name, state, last_run in tasks if _is_stale_task(name, state, last_run, now)]
    if not stale:
        return
    names = ", ".join(f"'{ps_escape(name)}'" for name in stale)
    script = f"""
$ProgressPreference = 'SilentlyContinue'
foreach ($name in @({names})) {{
    try {{
        Unregister-ScheduledTask -TaskName $name -TaskPath '\\' -Confirm:$false -ErrorAction Stop
    }} catch {{
        [Console]::Out.WriteLine($name)
    }}
}}
"""
    result = windows_shortcut.run_powershell(script, tag="media-remote", timeout=30.0)
    if result is None or result.returncode != 0:
        failed = stale
    else:
        failed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    removed = len(stale) - len(failed)
    if removed:
        logger.info(log_format.format_status("media-remote", f"一時タスクの残留を{removed}件削除"))
    if failed:
        logger.warning(
            log_format.format_status(
                "media-remote",
                f"一時タスクの残留を{len(failed)}件削除できない: {', '.join(failed)}。"
                "タスクスケジューラで権限と状態を確かめて手動で削除する",
            )
        )


def _startup_dir() -> pathlib.Path:
    appdata = os.environ.get("APPDATA")
    base = pathlib.Path(appdata) if appdata else pathlib.Path.home() / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _vbs_path() -> pathlib.Path:
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "media-remote" / "launch.vbs"


def _find_media_remote_exe() -> pathlib.Path | None:
    candidate = pathlib.Path.home() / ".local" / "bin" / "dotfiles-media-remote.exe"
    if candidate.is_file():
        return candidate
    return None


def _build_vbs_content(exe: pathlib.Path) -> str:
    exe_str = str(exe).replace('"', '""')
    return f'CreateObject("WScript.Shell").Run """{exe_str}"" serve", 0, False\n'


def _ensure_vbs(vbs: pathlib.Path, exe: pathlib.Path) -> bool:
    desired = _build_vbs_content(exe)
    try:
        if vbs.read_text(encoding="utf-8") == desired:
            return False
    except FileNotFoundError, UnicodeDecodeError:
        pass
    if not common.atomic_write_text(vbs, desired, tag="media-remote"):
        raise OSError(f"{vbs} の書き込みに失敗")
    logger.info(log_format.format_status("media-remote", f"VBSラッパー配置: {vbs}"))
    return True


def _shortcut_arguments(vbs: pathlib.Path) -> str:
    return f'"{vbs}"'

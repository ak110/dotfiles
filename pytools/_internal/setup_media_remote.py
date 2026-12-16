r"""メディアリモコン自動起動セットアップ（Windows / 役割media_remoteのホストのみ）。  pyfltr: allow-comment

Windowsスタートアップフォルダー
（`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`）配下に
`dotfiles-media-remote.lnk`を冪等配置する。

`.lnk`は`wscript.exe`経由でVBSラッパー
（`%LOCALAPPDATA%\dotfiles\media-remote\launch.vbs`）を起動し、
VBSラッパーが`dotfiles-media-remote.exe serve`を非表示ウィンドウで実行する。
これによりコンソール窓・タスクバーアイコンを抑止しつつ、
uv tool venvの`dotfiles-media-remote.exe`を確実に解決する。
役割media_remoteを持たないホストでは既存のショートカットとVBSラッパーを削除する。

役割media_remoteのホストでは、再導入しない回に配置に続けてmedia-remoteを停止してから起動する。
これはハングして応答しなくなったmedia-remoteを回復する対症療法であり、ハングの原因は未特定である。
停止の前に目印`%LOCALAPPDATA%\dotfiles\update-stopped\media-remote`を書き、起動できたら消す。
update-dotfilesが更新の間に止めたもの（目印がある場合）は本工程では起動せず、
更新を終える各層の共通の再開（`libexec/update_stopped.ps1`）が`resume_stopped`を呼んで起動し直す。`launch.vbs`と実行ファイルのパスは本モジュールだけが持つ。
"""

import base64
import datetime
import json
import logging
import os
import pathlib
import re
import subprocess
import uuid

lazy import filelock
lazy import psutil

from pytools._internal import common, host_roles, log_format, post_apply_outcome

logger = logging.getLogger(__name__)

LNK_NAME = "dotfiles-media-remote.lnk"
WSCRIPT_PATH = r"C:\Windows\System32\wscript.exe"
_TEMP_TASK_PREFIX = "dotfiles-media-remote-"
_TEMP_TASK_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
_TEMP_TASK_NAME = re.compile(rf"{re.escape(_TEMP_TASK_PREFIX)}(?P<started>\d{{8}}T\d{{6}}Z)-[0-9a-f]{{32}}")
_LEGACY_TEMP_TASK_NAME = re.compile(rf"{re.escape(_TEMP_TASK_PREFIX)}[0-9a-f]{{32}}")
# 起動はPowerShell全体を60秒で打ち切るため、その10倍より古い一時タスクは起動中の他方のものではない。  # pyfltr: allow-comment
_STALE_TASK_AGE = datetime.timedelta(minutes=10)
_REMOVABLE_TASK_STATES = frozenset({"Ready", "Disabled"})

STOPPED_MARKER_NAME = "media-remote"
REINSTALL_ENV = "DOTFILES_PYTOOLS_REINSTALL"

_STOP_TIMEOUT_SEC = 5.0


def run() -> post_apply_outcome.PostApplyOutcome:
    """役割media_remoteのホストの場合のみショートカット配置、それ以外では既存ショートカットを削除する。

    役割media_remoteのホストでは続けてmedia-remoteを再起動する。ショートカットとVBSラッパーの配置と削除、
    media-remoteの停止と起動の失敗は失敗と数える。
    """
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

    try:
        if not host_roles.has_role(host_roles.MEDIA_REMOTE):
            return post_apply_outcome.PostApplyOutcome(changed=_ensure_absent(lnk, vbs))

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
        vbs_changed = _ensure_vbs(vbs, exe)
        lnk_changed = _ensure_shortcut(lnk, vbs)
        _restart(vbs, exe)
    except OSError as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=str(error),
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=vbs_changed or lnk_changed)


def stopped_marker() -> pathlib.Path:
    """update-dotfilesが更新の間にmedia-remoteを止めたことを示す目印のパスを返す。  pyfltr: allow-comment"""
    local = os.environ.get("LOCALAPPDATA")
    base = pathlib.Path(local) if local else pathlib.Path.home() / "AppData" / "Local"
    return base / "dotfiles" / "update-stopped" / STOPPED_MARKER_NAME


def _clear_stopped() -> None:
    stopped_marker().unlink(missing_ok=True)


def resume_stopped() -> bool:
    """更新時に止めたmedia-remoteの稼働を確認した場合だけTrueを返す。

    共通の再開（`libexec/update_stopped.ps1`）がpytoolsのPythonで呼ぶ。起動できなければ目印を残してOSErrorを送る。
    終了処理が重なっても、目印の確認から消去までを直列化し、重複起動を防ぐ。
    pyfltr: allow-comment
    """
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
    # 停止から起動までの間に失敗・中断しても、共通の再開が起動し直せるよう先に目印を書く。  pyfltr: allow-comment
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
        try:
            process.kill()
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            raise OSError(f"media-remote (PID={process.pid}) を停止できない: {error}") from error
    _gone, alive = psutil.wait_procs(targets, timeout=_STOP_TIMEOUT_SEC)
    if alive:
        raise OSError(f"media-remote が停止しない: PID={', '.join(str(process.pid) for process in alive)}")


def _is_media_remote(info: dict[str, object], exe: pathlib.Path) -> bool:
    exe_text = str(exe).casefold()
    process_exe = info.get("exe")
    if isinstance(process_exe, str) and process_exe.casefold() == exe_text:
        return True
    cmdline = info.get("cmdline")
    if not isinstance(cmdline, list):
        return False
    joined = " ".join(str(part) for part in cmdline)
    return exe_text in joined.casefold() or "pytools.media_remote" in joined


def _start(vbs: pathlib.Path, exe: pathlib.Path) -> None:
    if not vbs.is_file():
        raise OSError(f"常駐の起動に必要なVBSがありません: {vbs}")
    arguments = _shortcut_arguments(vbs)
    now = datetime.datetime.now(datetime.UTC)
    _cleanup_stale_tasks(now)
    task_name = _temp_task_name(now)
    # DETACHED_PROCESSだけではWindows OpenSSHの起動単位から独立せず、CIM起動ではSession0になる。
    # 一時タスクに既存VBSを実行させることで、非表示・対話セッション・接続終了後の寿命をそろえる。
    script = rf"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$sessions = @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" | ForEach-Object {{
    $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid
    if ($owner.Sid -eq $identity.User.Value -and $_.SessionId -gt 0) {{ $_.SessionId }}
}})
if (-not $sessions.Count) {{ throw '同じユーザーの対話セッションがありません。Windowsへログオンして再実行してください。' }}
function Get-MediaRemotePid {{
    Get-CimInstance Win32_Process -Filter "Name='dotfiles-media-remote.exe'" | Where-Object {{
        $_.ExecutablePath -eq '{_ps_escape(str(exe))}' -and $_.SessionId -in $sessions -and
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
            $action = New-ScheduledTaskAction -Execute '{_ps_escape(WSCRIPT_PATH)}' -Argument '{_ps_escape(arguments)}'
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
    result = _run_powershell(script, timeout=60.0)
    if result is None or result.returncode != 0:
        raise OSError(f"対話セッションでmedia-remoteを起動できない: {common.format_cli_error(result)}")


def _temp_task_name(now: datetime.datetime) -> str:
    return f"{_TEMP_TASK_PREFIX}{now.strftime(_TEMP_TASK_TIME_FORMAT)}-{uuid.uuid4().hex}"


def _is_stale_task(name: str, state: str, last_run: datetime.datetime | None, now: datetime.datetime) -> bool:
    """一時タスクが、起動中の他方のものではない残留かを返す。  pyfltr: allow-comment

    Queued・Running・Unknownは他方の起動が進行中でありうるため残す。
    新形式の名前は埋め込んだ起動時刻で古さを判定する。
    時刻を持たない旧形式は登録日時を確実に得られないため、最終実行時刻で判定し、未実行なら残留とみなす。
    旧形式は名前に時刻を入れる前の版だけが作り、その版との同時起動はpytoolsの更新をまたぐ場面に限られるためである。
    いずれの形式にも当たらない名前は、他の用途のタスクでありうるため消さない。
    """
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
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$items = @(Get-ScheduledTask -TaskPath '\\' -TaskName '{_TEMP_TASK_PREFIX}*' -ErrorAction SilentlyContinue | ForEach-Object {{
    $info = Get-ScheduledTaskInfo -InputObject $_
    $lastRun = $null
    if ($info.LastRunTime.Year -gt 2000) {{ $lastRun = ([DateTimeOffset]$info.LastRunTime).ToUnixTimeSeconds() }}
    [pscustomobject]@{{ Name = $_.TaskName; State = [string]$_.State; LastRun = $lastRun }}
}})
ConvertTo-Json -InputObject $items -Compress
"""
    result = _run_powershell(script, timeout=30.0)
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
    names = ", ".join(f"'{_ps_escape(name)}'" for name in stale)
    script = f"""
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
foreach ($name in @({names})) {{
    try {{
        Unregister-ScheduledTask -TaskName $name -TaskPath '\\' -Confirm:$false -ErrorAction Stop
    }} catch {{
        [Console]::Out.WriteLine($name)
    }}
}}
"""
    result = _run_powershell(script, timeout=30.0)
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


def _run_powershell(script: str, *, timeout: float) -> subprocess.CompletedProcess[str] | None:
    return common.run_subprocess(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16le")).decode("ascii"),
        ],
        timeout=timeout,
        tag="media-remote",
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


def _ensure_absent(lnk: pathlib.Path, vbs: pathlib.Path) -> bool:
    changed = False
    for path in (lnk, vbs):
        if not path.is_file():
            continue
        try:
            path.unlink()
            logger.info(log_format.format_status("media-remote", f"対象外ホストのため削除: {path}"))
            changed = True
        except OSError as e:
            raise OSError(f"{path} の削除に失敗: {e}") from e
    return changed


def _build_vbs_content(exe: pathlib.Path) -> str:
    """VBSラッパー本文を生成する。

    `WScript.Shell.Run`の第1引数（コマンド文字列）でexe絶対パスをダブルクオートで
    囲む。VBS文字列リテラル内のダブルクオートは`""`でエスケープする。
    `WindowStyle=0`で非表示、`bWaitOnReturn=False`で即時復帰する。
    """
    exe_str = str(exe).replace('"', '""')
    return f'CreateObject("WScript.Shell").Run """{exe_str}"" serve", 0, False\n'


def _ensure_vbs(vbs: pathlib.Path, exe: pathlib.Path) -> bool:
    desired = _build_vbs_content(exe)
    if vbs.is_file() and vbs.read_text(encoding="utf-8") == desired:
        return False
    vbs.parent.mkdir(parents=True, exist_ok=True)
    vbs.write_text(desired, encoding="utf-8")
    logger.info(log_format.format_status("media-remote", f"VBSラッパー配置: {vbs}"))
    return True


def _ensure_shortcut(lnk: pathlib.Path, vbs: pathlib.Path) -> bool:
    if _is_up_to_date(lnk, vbs):
        return False
    if not _create_shortcut(lnk, vbs):
        raise OSError(f"ショートカット生成に失敗: {lnk}")
    logger.info(log_format.format_status("media-remote", f"ショートカット配置: {lnk}"))
    return True


def _shortcut_arguments(vbs: pathlib.Path) -> str:
    return f'"{vbs}"'


def _is_up_to_date(lnk: pathlib.Path, vbs: pathlib.Path) -> bool:
    if not lnk.is_file():
        return False
    actual = _read_shortcut(lnk)
    if actual is None:
        return False
    actual_target, actual_args = actual
    expected_args = _shortcut_arguments(vbs)
    # Windowsのファイルシステムはcase-insensitiveのため大小文字を揃えて比較する。
    return actual_target.lower() == WSCRIPT_PATH.lower() and actual_args.lower() == expected_args.lower()


def _read_shortcut(lnk: pathlib.Path) -> tuple[str, str] | None:
    """PowerShellで`WScript.Shell` COM経由でTargetPath/Argumentsを取得する。

    タブ文字（`[char]9`）をフィールド区切りに使う。
    Arguments・TargetPathにはタブが現れないため曖昧化しない。
    """
    sep = "\t"
    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{_ps_escape(str(lnk))}'); "
        "[Console]::Out.Write($s.TargetPath); "
        "[Console]::Out.Write([char]9); "
        "[Console]::Out.Write($s.Arguments)"
    )
    result = common.run_subprocess(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        timeout=30.0,
        tag="media-remote",
    )
    if result is None or result.returncode != 0:
        return None
    parts = result.stdout.split(sep, 1)
    if len(parts) != 2:
        return None
    return parts[0].strip(), parts[1].strip()


def _create_shortcut(lnk: pathlib.Path, vbs: pathlib.Path) -> bool:
    """PowerShellで`WScript.Shell` COM経由でショートカットを生成・上書きする。"""
    home = str(pathlib.Path.home())
    arguments = _shortcut_arguments(vbs)
    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{_ps_escape(str(lnk))}'); "
        f"$s.TargetPath = '{_ps_escape(WSCRIPT_PATH)}'; "
        f"$s.Arguments = '{_ps_escape(arguments)}'; "
        f"$s.WorkingDirectory = '{_ps_escape(home)}'; "
        "$s.WindowStyle = 7; "
        "$s.Save()"
    )
    result = common.run_subprocess(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        timeout=30.0,
        tag="media-remote",
    )
    return result is not None and result.returncode == 0


def _ps_escape(value: str) -> str:
    """PowerShellシングルクオート文字列内のエスケープ（`'`は`''`で表現する）。"""
    return value.replace("'", "''")

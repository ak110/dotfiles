"""`atk serve`を、画面を出さないサービスとして起動・停止する。

Linuxはsystemdのユーザーサービス、Windowsはタスクスケジューラのタスクで動かす。
Windowsでタスクを使うのは、次の3つを満たすためである。

- 起動した端末・SSH・`update-dotfiles`のどれが終わっても、時間切れで子孫ごと止められても、巻き込まれずに動き続ける。
- 昇格した端末やSSHから操作しても、ログオン中の画面と同じ非昇格の権限で動き、後で普段の端末から止められる。
- ログオン時に、更新を待たずに起動する。

`stop`は次の`start`かログオン（LinuxではPCの起動）まで続き、`update-dotfiles`は起動し直さない。
`update-dotfiles`が止めた時は別の値を残すので、途中で終わっても次の更新が起動する。
pyfltr: allow-comment(判断の理由)
"""

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator

import psutil

from agent_toolkit._atk import child_atk, serve_config, service_versions
from agent_toolkit._atk import serve_service_state as service_state
from agent_toolkit._atk import serve_windows_service as windows_service
from agent_toolkit._common import file_lock, json_file, plugin_environment, process_tree, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

LINUX_UNIT = "atk-serve.service"
_READY_SECONDS = 180.0
"""依存環境の準備から始める時も含める。 pyfltr: allow-comment(判断の理由)"""
_STOP_SECONDS = 20.0
_LAUNCH_SECONDS = 3.0
_OPERATION_SECONDS = _READY_SECONDS + _STOP_SECONDS + 60.0
_POLL_SECONDS = 0.2
_COMMAND_SECONDS = 60.0
_LOGS = "`atk serve logs`で起動の失敗を確かめて直し、`atk serve start`を再実行する"
_RESTART = (
    f"動いている間にポートを変えた後なら、`atk serve stop`の後に`atk serve start`を実行する。それでも応答しない時は、{_LOGS}"
)
_RETRY = "示したエラーの原因を直してから、同じ操作を再実行する"
_ENABLE = "`atk config set serve_service true`を実行してから`update-dotfiles`を実行する。端末で動かすだけなら`atk serve`を使う"


class OperationFailedError(ActionableError):
    """断ったのではなく、始めた操作が終わらなかった。 pyfltr: allow-comment(判断の理由)"""


@dataclasses.dataclass(frozen=True)
class Stopped:
    was_running: bool
    kept_until: str | None
    """更新が起動し直さないのはいつまでか。常駐させない端末では、停止の指定を残さないためNoneとする。
    pyfltr: allow-comment(判断の理由)
    """


def task_name() -> str:
    """保存先を隔離した試行が、普段のサービスのタスクを書き換えないようにする。 pyfltr: allow-comment(判断の理由)"""
    root = os.environ.get(storage_locations.STORAGE_ROOT_ENV)
    return "atk-serve" if not root else f"atk-serve-{hashlib.sha256(root.encode()).hexdigest()[:8]}"


@contextlib.contextmanager
def operation() -> Generator[None]:
    path = service_state.directory() / "service-operation.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            file_lock.acquire_until(lock, time.monotonic() + _OPERATION_SECONDS, target=str(path))
        except OSError as error:
            raise ActionableError(
                Check.OWNER.explain("別の操作がatk serveのサービスを起動か停止している"),
                next_action="少し待ってから再実行する",
            ) from error
        try:
            yield
        finally:
            file_lock.release_lock(lock)


def _alive(record: pathlib.Path) -> service_state.Running | None:
    running = service_state.read(record)
    if running is None:
        return None
    try:
        process = psutil.Process(running.pid)
        # 記録の後に作られたプロセスは、PIDを再利用した別物である。 pyfltr: allow-comment(外部制約)
        return running if process.create_time() <= running.started + 1 and process.is_running() else None
    except psutil.Error:
        return None


def launching() -> bool:
    return _alive(service_state.launcher_record()) is not None


def running(port: int) -> service_state.Running | None:
    return _alive(service_state.server_record(port))


def _answers(config: serve_config.ServeConfig) -> bool:
    host = service_versions.reachable_host(config.host)
    try:
        with socket.create_connection((host, config.port), timeout=1):
            return True
    except OSError:
        return False


def _run(argv: list[str], failure: str, next_action: str, *, timeout: float = _COMMAND_SECONDS) -> str:
    try:
        result = process_tree.run_with_timeout(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OperationFailedError(f"{failure}: {error}", next_action=next_action) from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-600:]
        raise OperationFailedError(f"{failure}（終了{result.returncode}）: {detail}", next_action=next_action)
    return result.stdout


def _powershell(body: str, failure: str, next_action: str) -> str:
    script = (
        "$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + body
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    return _run(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], failure, next_action)


def _quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _task_definition(root: pathlib.Path) -> dict[str, str]:
    pythonw = plugin_environment.base_python().with_name("pythonw.exe")
    arguments = [str(root / "agent_toolkit" / "_atk" / "serve_windows_service.py")]
    if storage := os.environ.get(storage_locations.STORAGE_ROOT_ENV):
        arguments.append(storage)
    return {"name": task_name(), "execute": str(pythonw), "arguments": subprocess.list2cmdline(arguments)}


def _task_record() -> pathlib.Path:
    return service_state.directory() / "service-task.json"


def _task_root() -> pathlib.Path:
    """作業ツリーやバージョンごとに変わる置き場所から実行しても、消えない場所を登録する。 pyfltr: allow-comment(判断の理由)"""
    if os.environ.get(storage_locations.STORAGE_ROOT_ENV):
        return child_atk.PLUGIN_ROOT
    checkout = service_versions.dotfiles_checkout(storage_locations.process_home())
    return child_atk.PLUGIN_ROOT if checkout is None else checkout / "agent-toolkit"


def register_task(root: pathlib.Path | None = None) -> bool:
    """既定の優先度（7）はCPUとディスクの両方で後回しにされ、起動が遅くなるため4にする。 pyfltr: allow-comment(外部制約)"""
    definition = _task_definition(_task_root() if root is None else root)
    if json_file.read_object(_task_record()) == definition:
        return False
    _powershell(
        f"""
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$action = New-ScheduledTaskAction -Execute {_quoted(definition["execute"])} -Argument {_quoted(definition["arguments"])}
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
$principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4 -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName {_quoted(definition["name"])} -TaskPath '\\' -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
""",
        "atk serveのタスクを登録できない",
        _RETRY,
    )
    service_state.directory().mkdir(parents=True, exist_ok=True)
    atomic_write(_task_record(), json.dumps(definition, ensure_ascii=False))
    return True


def unregister_task() -> bool:
    if not _task_record().is_file():
        return False
    with operation():
        _stop_windows("update")
        name = _quoted(task_name())
        _powershell(
            f"Get-ScheduledTask -TaskName {name} -TaskPath '\\' -ErrorAction Ignore | Unregister-ScheduledTask -Confirm:$false",
            "atk serveのタスクを消せない",
            _RETRY,
        )
        _task_record().unlink(missing_ok=True)
        service_state.clear_stopped()
    return True


def _start_windows(config: serve_config.ServeConfig) -> None:
    register_task()
    deadline = time.monotonic() + _READY_SECONDS
    requested = 0.0
    while True:
        launcher = _alive(service_state.launcher_record())
        server = running(config.port)
        if launcher is not None and server is not None and server.service and _answers(config):
            return
        now = time.monotonic()
        if now >= deadline:
            _raise_not_ready(config)
        # 直前の停止の終わりをタスク側が反映する前の起動要求は、断りなく捨てられる。 pyfltr: allow-comment(外部制約)
        if launcher is None and (not requested or now - requested >= _LAUNCH_SECONDS):
            if requested and not interactive_session():
                raise OperationFailedError(
                    "同じユーザーがWindowsへログオンしていないため、atk serveのサービスを起動できない",
                    next_action="Windowsへログオンする（ログオンすると自動で起動する）",
                )
            _request_task()
            requested = time.monotonic()
        time.sleep(_POLL_SECONDS)


def interactive_session() -> bool:
    user = psutil.Process().username()
    for process in psutil.process_iter(["name", "username"]):
        if (process.info["name"] or "").lower() == "explorer.exe" and process.info["username"] in (user, None):
            return True
    return False


def _request_task() -> None:
    command = f"Start-ScheduledTask -TaskName {_quoted(task_name())} -TaskPath '\\'"
    try:
        _powershell(command, "atk serveのタスクを起動できない", _LOGS)
    except ActionableError:
        # 登録の記録だけが残り、タスクが消されている時に登録し直す。 pyfltr: allow-comment(判断の理由)
        _task_record().unlink(missing_ok=True)
        register_task()
        _powershell(command, "atk serveのタスクを起動できない", _LOGS)


def _stop_windows(by: service_state.StoppedBy) -> bool:
    service_state.mark_stopped(by)
    launcher = _alive(service_state.launcher_record())
    if launcher is None:
        return False
    deadline = time.monotonic() + _STOP_SECONDS
    while _alive(service_state.launcher_record()) is not None:
        if time.monotonic() >= deadline:
            result = process_tree.stop_tree_by_pid(launcher.pid)
            if result is not None and result.residual:
                raise OperationFailedError(
                    f"atk serveのサービスが止まらない: {', '.join(result.descriptions())}",
                    next_action="タスクマネージャーで示したPIDを終了してから再実行する",
                )
            break
        time.sleep(_POLL_SECONDS)
    return True


def _raise_not_ready(config: serve_config.ServeConfig) -> None:
    detail = ""
    if os.name == "nt":
        with contextlib.suppress(OSError):
            detail = windows_service.launch_log().read_text(encoding="utf-8", errors="replace").strip()[-600:]
    raise OperationFailedError(
        f"atk serveを起動したが、{_READY_SECONDS:.0f}秒待っても{config.host}:{config.port}が応答しない"
        + (f": {detail}" if detail else ""),
        next_action=_RESTART,
    )


def _linux_unit_registered(isolated_action: str) -> bool:
    if os.environ.get(storage_locations.STORAGE_ROOT_ENV):
        raise ActionableError(
            Check.AUTHORITY.explain("保存先を隔離した環境から、普段のサービスは操作しない"), next_action=isolated_action
        )
    return shutil.which("systemctl") is not None and serve_config.linux_unit_path().is_file()


def _require_linux_unit() -> None:
    if not _linux_unit_registered("`atk serve --port <空きポート>`で起動する"):
        raise ActionableError("この端末には、atk serveのサービスが登録されていない", next_action=_ENABLE)


def _systemctl_active() -> bool:
    return (
        process_tree.run_with_timeout(
            ["systemctl", "--user", "is-active", "--quiet", LINUX_UNIT], stdin=subprocess.DEVNULL, timeout=_COMMAND_SECONDS
        ).returncode
        == 0
    )


def _start_linux(config: serve_config.ServeConfig) -> None:
    _run(["systemctl", "--user", "start", LINUX_UNIT], "atk serveのサービスを起動できない", _LOGS)
    next_check = time.monotonic()
    deadline = next_check + _READY_SECONDS
    while not _answers(config):
        now = time.monotonic()
        if now >= deadline:
            _raise_not_ready(config)
        if now >= next_check:
            _check_linux_start(min(2.0, deadline - now))
            next_check = time.monotonic() + 1.0
        time.sleep(_POLL_SECONDS)


def _check_linux_start(timeout: float) -> None:
    try:
        output = _run(
            ["systemctl", "--user", "show", LINUX_UNIT, "-p", "ActiveState,SubState,Result,ExecMainStatus,InvocationID"],
            "atk serveの状態を取得できない",
            _LOGS,
            timeout=timeout,
        )
    except OperationFailedError:
        return
    state = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if state.get("ActiveState") != "failed" and state.get("SubState") != "auto-restart":
        return
    reason = f"atk serveのサービスが異常終了した（{state.get('Result', 'failed')}, status={state.get('ExecMainStatus', '?')}）"
    if invocation := state.get("InvocationID"):
        with contextlib.suppress(OperationFailedError):
            log = _run(
                ["journalctl", "--user", f"_SYSTEMD_INVOCATION_ID={invocation}", "-n", "10", "-o", "cat", "--no-pager", "-q"],
                "atk serveの起動ログを取得できない",
                _LOGS,
                timeout=2.0,
            )
            if detail := log.strip()[-600:]:
                reason += f": {detail}"
    raise OperationFailedError(reason, next_action=_LOGS)


def _require_enabled() -> None:
    if not serve_config.resident():
        raise ActionableError(
            "この端末では、atk serveを常駐させない設定になっている",
            next_action="`atk config set serve_service true`を実行してから、`atk serve start`を再実行する。"
            "端末で動かすだけなら`atk serve`を使う",
        )


def foreground(config: serve_config.ServeConfig) -> str | None:
    """サービスではないものが待受のポートを使っていれば、何が使っているかを返す。

    稼働中の記録を残さない前のバージョンは、ポートの応答で見つける。
    Linuxでは、入れ替える前のサービスも記録を残していないため、systemdの状態と合わせて見分ける。
    pyfltr: allow-comment(判断の理由)
    """
    server = running(config.port)
    if server is not None:
        if server.service:
            return None
        return f"端末で起動したatk serveがポート{config.port}で動いている（PID {server.pid}）"
    if not _answers(config) or (sys.platform != "win32" and _systemctl_active()):
        return None
    return f"端末で起動した前のバージョンのatk serveか、ほかのプログラムが、ポート{config.port}を使っている"


def _reject_foreground(config: serve_config.ServeConfig) -> None:
    if (holder := foreground(config)) is not None:
        raise ActionableError(
            Check.OWNER.explain(holder),
            next_action="その端末でCtrl+Cを押して（ほかのプログラムなら終了して）から、`atk serve start`を再実行する",
        )


def start(waiting: Callable[[float], None]) -> serve_config.ServeConfig:
    config = serve_config.resolve_config()
    if sys.platform != "win32":
        _require_linux_unit()
    else:
        _require_enabled()
    with operation():
        _reject_foreground(config)
        service_state.clear_stopped()
        waiting(_READY_SECONDS)
        if sys.platform == "win32":
            _start_windows(config)
        else:
            _start_linux(config)
    return config


def stop() -> Stopped:
    """設定によらず、動いているサービスを止める。
    停止の指定は、常駐させる端末にだけ残す。ほかの端末に残すと、後で常駐を有効にしても、更新が起動しない。
    pyfltr: allow-comment(判断の理由)
    """
    if sys.platform == "win32":
        with operation():
            was_running = _stop_windows("user")
            if serve_config.resident() and _task_record().is_file():
                return Stopped(was_running, "ログオン")
            service_state.clear_stopped()
            return Stopped(was_running, None)
    if not _linux_unit_registered("止めるatk serveを起動した端末でCtrl+Cを押す"):
        return Stopped(was_running=False, kept_until=None)
    with operation():
        was_running = _systemctl_active()
        _run(
            ["systemctl", "--user", "stop", LINUX_UNIT],
            "atk serveのサービスを止められない",
            f"`systemctl --user status {LINUX_UNIT}`で状態を確かめ、`atk serve stop`を再実行する",
        )
        if not serve_config.resident():
            service_state.clear_stopped()
            return Stopped(was_running, None)
        # 起動の途中のサーバーが目印を消すため、止め終えてから置く。 pyfltr: allow-comment(判断の理由)
        service_state.mark_stopped("user")
        return Stopped(was_running, "PCの起動")


def restart_for_update() -> bool:
    """`update-dotfiles`がWindowsで新しいバージョンへ入れ替える。Linuxの入れ替えは、`dotfiles`側のsystemdの設定工程が行う。
    更新がバージョンを調べている間に、ユーザーが止めたか端末で起動した時は、触れずにFalseを返す。
    pyfltr: allow-comment(判断の理由)
    """
    config = serve_config.resolve_config()
    with operation():
        if service_state.stopped_by() == "user" or foreground(config) is not None:
            return False
        _stop_windows("update")
        service_state.clear_stopped()
        _start_windows(config)
    return True

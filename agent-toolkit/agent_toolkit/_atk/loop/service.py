"""process-loopのスーパーバイザーをsystemdのユーザーサービスとして常駐させる。

設定`process_loop_service`の保存で`config.save_mutable_settings`が`saving`を呼び、設定を書き込む前にサービスの状態を設定値へそろえる。
`atk serve`と違い`update-dotfiles`ではなく設定の保存を契機にするのは、設定画面で有効にした時点で起動するためである。
設定は環境変数で上書きしない（`SAVED_ONLY_KEYS`）。保存と連動しない値のために、サービスの状態と画面の表示がずれるのを防ぐ。
有効にするとunitを配置して起動し、スーパーバイザーがサービスの中で稼働したことを確かめてから戻る。
unitは`WantedBy=default.target`とlingerにより、PCの再起動後にログインを待たずに起動する。
異常終了（強制終了を含む）は`Restart=on-failure`で起動し直す。スーパーバイザーの状態はファイルにあるので、起動し直したスーパーバイザーが続きから動く。
`atk wi process-loop stop`による終了は終了コード0なので、systemdは起動し直さない。
オーケストレーターが続けて止まったときはスーパーバイザーが終わらずに休止して再び試すので（`supervisor.py`の`FAILURE_PAUSE_SECONDS`）、systemdの起動し直しに頼らない。

unitの`ExecStart`はログインシェルの`atk`を使う。配布物のパス（`releases/<ハッシュ>/`）は更新で退役するため書かない。
サービスを止めても共有のagents_serverと担当のCLIが続くように、全世代が別のcgroupへ移ってから停止対象を広げる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import getpass
import os
import pathlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager

import psutil

from agent_toolkit._atk.config_settings import PROCESS_LOOP_SERVICE_SETTING as SETTING
from agent_toolkit._atk.loop import drain
from agent_toolkit._common import file_lock, loop_cgroup, process_tree, storage_locations
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_SYSLOG_IDENTIFIER = "atk-process-loop"
UNIT = loop_cgroup.UNIT
in_service = loop_cgroup.in_service
LOGS_COMMAND = "atk wi process-loop logs"
_COMMAND_SECONDS = 30.0
_START_SECONDS = 120.0
_RESTORE_SECONDS = 4 * _COMMAND_SECONDS
SAVE_SECONDS = 300.0
_POLL_SECONDS = 1.0
_LOGIN_SHELL = "/bin/bash"

UNIT_CONTENT = f"""[Unit]
Description=agent-toolkit process-loop supervisor (atk wi process-loop run)
After=network.target

[Service]
Type=simple
WorkingDirectory=%h
SyslogIdentifier={_SYSLOG_IDENTIFIER}
ExecStart={_LOGIN_SHELL} -lc 'exec atk wi process-loop run'
Restart=on-failure
RestartSec=10
TimeoutStopSec=30

[Install]
WantedBy=default.target
"""

Restore = Callable[[], None]

_deadline: float | None = None


def unit_path() -> pathlib.Path:
    return storage_locations.user_directory("XDG_CONFIG_HOME", ".config", os.environ) / "systemd" / "user" / UNIT


def _remaining(*, reserve: float = 0.0) -> float:
    if _deadline is None:
        return _COMMAND_SECONDS
    return _deadline - reserve - time.monotonic()


def _run(argv: Sequence[str], *, restoring: bool = False) -> subprocess.CompletedProcess[str]:
    left = _remaining(reserve=0.0 if restoring else _RESTORE_SECONDS)
    if left <= 0:
        return subprocess.CompletedProcess(list(argv), 124, "", "保存の待ち上限を超えた")
    try:
        return process_tree.run_with_timeout(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=min(_COMMAND_SECONDS, left),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(list(argv), 127, "", str(error))


def _systemctl(*arguments: str, restoring: bool = False) -> subprocess.CompletedProcess[str]:
    return _run(["systemctl", "--user", *arguments], restoring=restoring)


def _detail(result: subprocess.CompletedProcess[str]) -> str:
    text = (result.stderr or result.stdout or "").strip()
    return f"終了{result.returncode}: {text[-300:]}" if text else f"終了{result.returncode}"


def _check(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode == 0:
        return
    raise ActionableError(
        f"process-loopのサービスを{action}できない（{_detail(result)}）",
        next_action=f"`{LOGS_COMMAND}`で原因を確かめて直し、設定をもう一度保存する",
    )


def supported() -> bool:
    return sys.platform.startswith("linux") and shutil.which("systemctl") is not None


def _state_directory() -> pathlib.Path:
    from agent_toolkit._atk.loop import runner  # noqa: PLC0415

    return runner.root()


def _supervisor_pid() -> int | None:
    from agent_toolkit._atk.loop import state_file  # noqa: PLC0415

    directory = _state_directory()
    if not state_file.is_running(directory):
        return None
    pid = (state_file.read_heartbeat(directory) or {}).get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


@contextmanager
def saving(value: str) -> Generator[Restore]:
    global _deadline  # noqa: PLW0603
    lock_path = _state_directory().parent / "service.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError as error:
            raise ActionableError(
                Check.OWNER.explain(f"別の保存がprocess-loopのサービスを操作しているため、設定{SETTING}を保存できない"),
                next_action="少し待ってから、設定画面を読み込み直して保存し直す",
            ) from error
        _deadline = time.monotonic() + SAVE_SECONDS
        try:
            yield enable() if value == "true" else disable()
        finally:
            _deadline = None
            file_lock.release_lock(handle)


def _enabled() -> bool:
    return _systemctl("is-enabled", UNIT).returncode == 0


def _active_state() -> str:
    return _systemctl("is-active", UNIT).stdout.strip()


def _observed_state() -> tuple[bool, bool]:
    """`is-enabled`・`is-active`は状態を標準出力に書く。
    タイムアウトや接続の失敗では何も書かないので、それを無効・停止と取り違えると、失敗後の復元が稼働中のサービスを止
    めてしまう。 pyfltr: allow-comment(判断の理由)
    """
    enabled = _systemctl("is-enabled", UNIT)
    active = _systemctl("is-active", UNIT)
    enabled_state, active_state = enabled.stdout.strip(), active.stdout.strip()
    if not enabled_state or not active_state:
        failed = enabled if not enabled_state else active
        raise ActionableError(
            f"process-loopのサービスの状態を確かめられないため、変更しない（{_detail(failed)}）",
            next_action=f"`{LOGS_COMMAND}`で状態を確かめてから、設定をもう一度保存する",
        )
    return enabled.returncode == 0, active_state == "active"


def status_line() -> str | None:
    if not supported():
        return None
    if not unit_path().exists():
        return f"サービス: 未設定（`atk config set {SETTING} true`か設定画面で常駐させる）"
    enabled = "有効" if _enabled() else "無効"
    return f"サービス: {UNIT}（{enabled}、{_active_state() or '状態不明'}）"


def diagnostic_status() -> subprocess.CompletedProcess[str]:
    return _systemctl("show", "--no-pager", "--property=LoadState,ActiveState,SubState,Result", UNIT)


def diagnostic_journal(since: str | None = None, priority: str | None = None) -> subprocess.CompletedProcess[str]:
    filters = ["--since", since] if since else ["-n", "80"]
    if priority:
        filters.extend(["--priority", priority])
    return _run(
        [
            "journalctl",
            "--user",
            "-u",
            UNIT,
            "-t",
            _SYSLOG_IDENTIFIER,
            "-t",
            "bash",
            "-t",
            "systemd",
            *filters,
            "--no-pager",
            "--full",
        ]
    )


def _safe_to_migrate(owned: set[int]) -> bool:
    result = _systemctl("show", UNIT, "-p", "ControlGroup", "--value")
    if result.returncode:
        return False
    try:
        group = result.stdout.strip()
        return (not group and not owned) or loop_cgroup.members(group) <= owned
    except OSError, ValueError:
        return False


def _with_launchers(pid: int) -> set[int]:
    return {pid} | {parent.pid for parent in psutil.Process(pid).parents() if in_service(parent.pid)}


def migrate(children: set[int]) -> bool:
    if os.environ.get(storage_locations.STORAGE_ROOT_ENV) or not in_service(os.getpid()):
        return True
    path = unit_path()
    if not path.exists() or path.read_text(encoding="utf-8") == UNIT_CONTENT:
        return True
    lock = _state_directory().parent / "service.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        file_lock.acquire_lock(handle, blocking=False)
        try:
            old = path.read_text(encoding="utf-8")
            if not _safe_to_migrate(_with_launchers(os.getpid()) | children):
                return False
            atomic_write(path, UNIT_CONTENT)
            try:
                _check(_systemctl("daemon-reload"), "読み込み直")
            except BaseException:
                atomic_write(path, old)
                raise
        finally:
            file_lock.release_lock(handle)
    return True


def enable() -> Restore:
    if not supported():
        raise ActionableError(
            "process-loopのサービス化はsystemdのあるLinuxだけに対応する",
            next_action="この端末では`atk wi process-loop run`を端末で起動する",
        )
    _require_user_manager()
    pid = _supervisor_pid()
    if pid is not None and not in_service(pid):
        raise ActionableError(
            Check.OWNER.explain(f"process-loopが既に端末から稼働している（PID {pid}）ため、サービスとして起動できない"),
            next_action=(
                "`atk wi process-loop stop`で止め、`atk wi process-loop status`で停止を確かめてから、もう一度有効にする"
            ),
        )
    if pid is None:
        _require_login_atk()
    _require_linger()
    path = unit_path()
    current = path.read_text(encoding="utf-8") if path.exists() else None
    if pid is not None and current == UNIT_CONTENT and _enabled():
        return lambda: None
    write = current is None or (pid is None and current != UNIT_CONTENT)
    if write and current is not None and not _safe_to_migrate(set()):
        raise ActionableError(
            "旧サービスに共有プロセスが残っている可能性があります", next_action="旧世代の退役後に設定を保存し直す"
        )
    restore = _snapshot()
    try:
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, UNIT_CONTENT)
        _check(_systemctl("daemon-reload"), "読み込み直")
        if pid is None:
            drain.clear(_state_directory())
            _check(_systemctl("enable", "--now", UNIT), "有効に")
            _wait_until_running()
        else:
            _check(_systemctl("enable", UNIT), "有効に")
    except BaseException as error:
        undo(restore, error)
        raise
    return restore


def disable_autostart() -> None:
    """終了待ちで止まるスーパーバイザーが自分のサービスの中から呼ぶため、`disable --now`もunitの削除も使わない。
    pyfltr: allow-comment(判断の理由)
    """
    if os.environ.get(storage_locations.STORAGE_ROOT_ENV) or not supported() or not unit_path().exists():
        return
    from agent_toolkit._atk import config  # noqa: PLC0415

    lock_path = _state_directory().parent / "service.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError as error:
            raise ActionableError(
                Check.OWNER.explain("別の保存がprocess-loopのサービスを操作している"), next_action="次の点検で再試行する"
            ) from error
        try:
            _check(_systemctl("disable", UNIT), "無効に")
            config.save_service_setting("false")
        finally:
            file_lock.release_lock(handle)


def disable() -> Restore:
    path = unit_path()
    if not supported() or not path.exists():
        return lambda: None
    restore = _snapshot()
    try:
        _check(_systemctl("disable", "--now", UNIT), "止め")
        path.unlink(missing_ok=True)
        _check(_systemctl("daemon-reload"), "読み込み直")
    except BaseException as error:
        undo(restore, error)
        raise
    return restore


def _snapshot() -> Restore:
    path = unit_path()
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    was_enabled, was_active = _observed_state() if previous is not None else (False, False)

    def restore() -> None:
        failures: list[str] = []
        try:
            if previous is None:
                if path.exists():
                    failures += _failed(_systemctl("disable", "--now", UNIT, restoring=True))
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous)
        except OSError as error:
            failures.append(str(error))
        failures += _failed(_systemctl("daemon-reload", restoring=True))
        if previous is not None:
            failures += _failed(_systemctl("enable" if was_enabled else "disable", UNIT, restoring=True))
            failures += _failed(_systemctl("start" if was_active else "stop", UNIT, restoring=True))
        if failures:
            raise ActionableError(
                f"process-loopのサービスを操作前の状態へ戻せなかった（{' / '.join(failures)}）",
                next_action=f"`{LOGS_COMMAND}`で状態を確かめ、設定{SETTING}を望む値でもう一度保存してそろえる",
            )

    return restore


def _failed(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [] if result.returncode == 0 else [_detail(result)]


def undo(restore: Restore, error: BaseException) -> None:
    try:
        restore()
    except ActionableError as failure:
        reason = error.reason if isinstance(error, ActionableError) else str(error)
        raise ActionableError(f"{reason}。{failure.reason}", next_action=failure.next_action) from error


def _require_user_manager() -> None:
    result = _systemctl("show-environment")
    if result.returncode == 0:
        return
    raise ActionableError(
        f"この端末のユーザーのsystemdに接続できないため、process-loopをサービスにできない（{_detail(result)}）",
        next_action=f"ログインしたセッション（SSHを含む）から保存し直す。直らなければ`{LOGS_COMMAND}`で状態を確かめる",
    )


def _require_login_atk() -> None:
    result = _run([_LOGIN_SHELL, "-lc", "command -v atk"])
    if result.returncode != 0 or not result.stdout.strip():
        raise ActionableError(
            "ログインシェルから`atk`を起動できないため、サービスの起動コマンドを解決できない",
            next_action="ログインシェルのPATHに`atk`を通す（dotfilesの端末では`update-dotfiles`を実行する）",
        )


def _require_linger() -> None:
    user = getpass.getuser()
    state = _run(["loginctl", "show-user", user, "--property=Linger", "--value"])
    if state.returncode == 0 and state.stdout.strip() == "yes":
        return
    if _run(["loginctl", "enable-linger"]).returncode == 0:
        return
    raise ActionableError(
        "lingerを有効にできないため、PCの再起動後にログイン無しでサービスを起動できない",
        next_action=f"`sudo loginctl enable-linger {user}`を実行してから、もう一度有効にする",
    )


def _wait_until_running() -> None:
    deadline = time.monotonic() + min(_START_SECONDS, _remaining(reserve=_RESTORE_SECONDS))
    while time.monotonic() < deadline:
        pid = _supervisor_pid()
        if pid is not None and in_service(pid):
            return
        if _active_state() in ("failed", "inactive"):
            break
        time.sleep(_POLL_SECONDS)
    raise ActionableError(
        f"process-loopのサービスを起動したが、スーパーバイザーが稼働しなかった（状態: {_active_state() or '不明'}）",
        next_action=f"`{LOGS_COMMAND}`で起動の失敗を確かめて直し、設定をもう一度保存する",
    )

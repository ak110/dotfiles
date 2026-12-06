"""process-loopの監督をsystemdのユーザーサービスとして常駐させる。  pyfltr: allow-comment

設定`process_loop_service`の保存の前に`config.save_mutable_settings`が呼び、サービスの状態を設定値へそろえる。
有効にするとunitを配置して起動し、監督がサービスの中で稼働したことを確かめてから戻る。
unitは`WantedBy=default.target`とlingerにより、PCの再起動後にログインを待たずに起動する。
異常終了（強制終了を含む）は`Restart=on-failure`で起動し直す。監督の状態はファイルにあるので、起動し直した監督が続きから動く。
`atk wi process-loop stop`や統括が続けて止まった時の終了は終了コード0なので、systemdは起動し直さない。

unitの`ExecStart`はログインシェルの`atk`を使う。配布物のパス（`releases/<ハッシュ>/`）は更新で退役するため書かない。
`KillMode=process`にするのは、監督が起動したagents_server（ホストの全会話が共有する）と担当のCLIを、
サービスの停止で巻き込んで止めないためである。
"""

from __future__ import annotations

import getpass
import os
import pathlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

from agent_toolkit._atk.config_settings import PROCESS_LOOP_SERVICE_SETTING as SETTING
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError

UNIT = "atk-process-loop.service"
_COMMAND_SECONDS = 30.0
START_SECONDS = 120.0
"""有効にしてから監督がサービスの中で稼働するまでの待ち上限。初回の依存環境の準備を含む。  pyfltr: allow-comment"""
_POLL_SECONDS = 1.0
_LOGIN_SHELL = "/bin/bash"

UNIT_CONTENT = f"""[Unit]
Description=agent-toolkit process-loop supervisor (atk wi process-loop run)
After=network.target

[Service]
Type=simple
WorkingDirectory=%h
ExecStart={_LOGIN_SHELL} -lc 'exec atk wi process-loop run'
Restart=on-failure
RestartSec=10
KillMode=process
TimeoutStopSec=30

[Install]
WantedBy=default.target
"""

Restore = Callable[[], None]


def unit_path() -> pathlib.Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(pathlib.Path.home() / ".config")
    return pathlib.Path(base) / "systemd" / "user" / UNIT


def _run(argv: Sequence[str], timeout: float = _COMMAND_SECONDS) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return subprocess.CompletedProcess(list(argv), 127, "", str(error))


def _systemctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return _run(["systemctl", "--user", *arguments])


def _detail(result: subprocess.CompletedProcess[str]) -> str:
    text = (result.stderr or result.stdout or "").strip()
    return f"終了{result.returncode}: {text[-300:]}" if text else f"終了{result.returncode}"


def _check(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode == 0:
        return
    raise ActionableError(
        f"process-loopのサービスを{action}できない（{_detail(result)}）",
        next_action=(
            f"`systemctl --user status {UNIT}`と`journalctl --user -u {UNIT}`で原因を確かめて直し、設定をもう一度保存する"
        ),
    )


def supported() -> bool:
    return sys.platform.startswith("linux") and shutil.which("systemctl") is not None


def in_service(pid: int) -> bool:
    """PIDがこのサービスのcgroupで動いているか。  pyfltr: allow-comment"""
    try:
        text = pathlib.Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(line.rstrip().endswith(f"/{UNIT}") for line in text.splitlines())


def _supervisor_pid() -> int | None:
    # 監督の部品は設定のモジュールを読むので、設定の保存から呼ばれる時の循環を避けて使う時だけ読む。  # pyfltr: allow-comment
    from agent_toolkit._atk.loop import runner  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    directory = runner.root()
    if not runner.is_running(directory):
        return None
    pid = (runner.read_heartbeat(directory) or {}).get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def _enabled() -> bool:
    return _systemctl("is-enabled", UNIT).returncode == 0


def _active_state() -> str:
    return _systemctl("is-active", UNIT).stdout.strip()


def status_line() -> str | None:
    """`atk wi process-loop status`に出すサービスの状態。対応しない端末では`None`。  pyfltr: allow-comment"""
    if not supported():
        return None
    if not unit_path().exists():
        return f"サービス: 未設定（`atk config set {SETTING} true`か設定画面で常駐させる）"
    enabled = "有効" if _enabled() else "無効"
    return f"サービス: {UNIT}（{enabled}、{_active_state() or '状態不明'}）"


def apply(value: str) -> Restore:
    """設定値`true`・`false`へサービスの状態をそろえ、設定の保存に失敗した時に元へ戻す操作を返す。

    サービスを操作できない時は`ActionableError`を送出する。呼出元は設定を保存しない。  pyfltr: allow-comment
    """
    if value == "true":
        return enable()
    return disable()


def enable() -> Restore:
    if not supported():
        raise ActionableError(
            "process-loopのサービス化はsystemdのあるLinuxだけに対応する",
            next_action="この端末では`atk wi process-loop run`を端末で起動する",
        )
    pid = _supervisor_pid()
    if pid is not None and not in_service(pid):
        raise ActionableError(
            f"process-loopが既に端末から稼働している（PID {pid}）ため、サービスとして起動できない",
            next_action=(
                "`atk wi process-loop stop`で止め、`atk wi process-loop status`で停止を確かめてから、もう一度有効にする"
            ),
        )
    if pid is not None:
        # 既にこのサービスで稼働している。同じ値の再保存は何もしない。  # pyfltr: allow-comment
        return lambda: None
    _require_login_atk()
    _require_linger()
    restore = _snapshot()
    path = unit_path()
    try:
        if not path.exists() or path.read_text(encoding="utf-8") != UNIT_CONTENT:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, UNIT_CONTENT)
        _check(_systemctl("daemon-reload"), "読み込み直")
        _check(_systemctl("enable", "--now", UNIT), "有効に")
        _wait_until_running()
    except BaseException as error:
        undo(restore, error)
        raise
    return restore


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
    """unitの有無と内容、有効状態、稼働状態を記録し、それぞれを操作前へ戻す操作を返す。  pyfltr: allow-comment"""
    path = unit_path()
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    was_enabled = previous is not None and _enabled()
    was_active = previous is not None and _active_state() == "active"

    def restore() -> None:
        failures: list[str] = []
        try:
            if previous is None:
                if path.exists():
                    failures += _failed(_systemctl("disable", "--now", UNIT))
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous)
        except OSError as error:
            failures.append(str(error))
        failures += _failed(_systemctl("daemon-reload"))
        if previous is not None:
            failures += _failed(_systemctl("enable" if was_enabled else "disable", UNIT))
            failures += _failed(_systemctl("start" if was_active else "stop", UNIT))
        if failures:
            raise ActionableError(
                f"process-loopのサービスを操作前の状態へ戻せなかった（{' / '.join(failures)}）",
                next_action=(
                    f"`systemctl --user status {UNIT}`で状態を確かめ、設定{SETTING}を望む値でもう一度保存してそろえる"
                ),
            )

    return restore


def _failed(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [] if result.returncode == 0 else [_detail(result)]


def undo(restore: Restore, error: BaseException) -> None:
    """失敗した操作の後にサービスを戻す。戻せなければ元の失敗と合わせて送出する。  pyfltr: allow-comment"""
    try:
        restore()
    except ActionableError as failure:
        reason = error.reason if isinstance(error, ActionableError) else str(error)
        raise ActionableError(f"{reason}。{failure.reason}", next_action=failure.next_action) from error


def _require_login_atk() -> None:
    result = _run([_LOGIN_SHELL, "-lc", "command -v atk"])
    if result.returncode != 0 or not result.stdout.strip():
        raise ActionableError(
            "ログインシェルから`atk`を起動できないため、サービスの起動コマンドを解決できない",
            next_action="ログインシェルのPATHに`atk`を通す（dotfilesの端末では`update-dotfiles`を実行する）",
        )


def _require_linger() -> None:
    """再起動後にログイン無しで起動させるため、lingerを有効にする。sudoが要る時は案内して止める。  pyfltr: allow-comment"""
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
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        pid = _supervisor_pid()
        if pid is not None and in_service(pid):
            return
        if _active_state() in ("failed", "inactive"):
            break
        time.sleep(_POLL_SECONDS)
    raise ActionableError(
        f"process-loopのサービスを起動したが、監督が稼働しなかった（状態: {_active_state() or '不明'}）",
        next_action=f"`journalctl --user -u {UNIT}`で起動の失敗を確かめて直し、設定をもう一度保存する",
    )

import contextlib
import dataclasses
import getpass
import logging
import os
import pathlib
import subprocess
import time
from collections.abc import Callable

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)


# `~/.local/bin`をmiseのshimより先に置き、実体を持つコマンドを優先する。
# `ExecStart`を絶対パスで書いても、起動されたプログラムが実行ファイル名で解決する
# 外部コマンドには及ばないためである。 pyfltr: allow-comment(判断の理由)
USER_UNIT_PATH_ENVIRONMENT = (
    "Environment=PATH=%h/.local/bin:%h/.local/share/mise/shims:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
)

_RESTART_WAIT_SECONDS = 30.0
_RESTART_POLL_SECONDS = 0.2
_STOPPED_STATES = {"failed", "inactive"}
_CGROUP_ROOT = pathlib.Path("/sys/fs/cgroup")

_USER_MANAGER_UNREACHABLE_MARKER = "Failed to connect to user scope bus"


class SetupError(RuntimeError):
    pass


class UserManagerUnavailableError(SetupError):
    def __init__(self, message: str, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


def _failure_message(subject: str, label: str, result: subprocess.CompletedProcess[str] | None) -> str:
    if result is None:
        return f"{subject}の{label}に失敗しました ({common.format_cli_error(result)})"
    return f"{subject}の{label}に失敗しました (exit {result.returncode}): {common.format_cli_error(result)}"


def _raise_if_user_manager_unavailable(subject: str, label: str, result: subprocess.CompletedProcess[str] | None) -> None:
    if result is None or result.returncode == 0 or _USER_MANAGER_UNREACHABLE_MARKER not in (result.stderr or ""):
        return
    uid = os.getuid()
    raise UserManagerUnavailableError(
        f"systemdのユーザーマネージャーが稼働していないため{subject}の{label}を実行できません: "
        f"{common.format_cli_error(result)}",
        f"`sudo systemctl start user@{uid}.service`でユーザーマネージャーを起動してから`update-dotfiles`を再実行してください。",
    )


def _raise_systemctl_failure(subject: str, label: str, result: subprocess.CompletedProcess[str] | None) -> None:
    if result is not None and result.returncode == 0:
        return
    _raise_if_user_manager_unavailable(subject, label, result)
    raise SetupError(_failure_message(subject, label, result))


def _unit_matches(unit_path: pathlib.Path, unit_content: str) -> bool:
    try:
        return unit_path.read_text(encoding="utf-8") == unit_content
    except FileNotFoundError:
        return False


def _ensure_unit_content(unit_path: pathlib.Path, unit_content: str, log_tag: str) -> bool:
    if _unit_matches(unit_path, unit_content):
        return False
    if not common.atomic_write_text(unit_path, unit_content, mode=0o644, tag=log_tag):
        raise OSError(f"{unit_path} の書き込みに失敗")
    logger.info(log_format.format_status(log_tag, f"ユニット配置: {unit_path}"))
    return True


def setup(
    *,
    unit_path: pathlib.Path,
    executable_path: pathlib.Path,
    unit_content: str,
    log_tag: str,
    service_name: str,
    restart_needed: bool = False,
    restart_reason: str = "ランチャー更新",
    journal_identifier: str | None = None,
) -> bool:
    if not executable_path.is_file():
        logger.info(
            log_format.format_status(
                log_tag,
                f"実行ファイルが未配置: {executable_path}。`update-dotfiles`を再実行して実行ファイルを配置する",
            ),
            extra=log_format.SHOW,
        )
        return False
    pending = unit_path.with_name(f".{unit_path.name}.restart-pending")
    resumed = pending.exists()
    if restart_needed or not _unit_matches(unit_path, unit_content):
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        pending.touch()
    changed = _ensure_unit_content(unit_path, unit_content, log_tag)
    commands: list[tuple[list[str], float, str]] = []
    if changed or resumed:
        reload_result = common.run_subprocess(["systemctl", "--user", "daemon-reload"], timeout=15.0, tag=log_tag)
        _raise_systemctl_failure(service_name, "daemon-reload", reload_result)
    enabled = common.run_subprocess(["systemctl", "--user", "is-enabled", service_name], timeout=15.0, tag=log_tag)
    if enabled is None:
        raise SetupError(f"{service_name}の有効状態を取得できません")
    _raise_if_user_manager_unavailable(service_name, "有効状態の取得", enabled)
    if enabled.returncode != 0:
        commands.append((["systemctl", "--user", "enable", service_name], 15.0, "enable"))
    active = common.run_subprocess(["systemctl", "--user", "is-active", service_name], timeout=15.0, tag=log_tag)
    if active is None:
        raise SetupError(f"{service_name}の稼働状態を取得できません")
    _raise_if_user_manager_unavailable(service_name, "稼働状態の取得", active)
    reasons = []
    if changed:
        reasons.append("ユニット更新")
    if restart_needed:
        reasons.append(restart_reason)
    if resumed:
        reasons.append("前回の反映の再試行")
    if enabled.returncode != 0:
        reasons.append("初回有効化")
    if active.returncode != 0:
        reasons.append("非稼働")
    needs_restart = bool(reasons)
    if needs_restart and journal_identifier is not None:
        message = f"{service_name}を再起動します: {', '.join(reasons)}"
        try:
            journal_result = subprocess.run(
                ["systemd-cat", f"--identifier={journal_identifier}", "--priority=info"],
                input=f"{message}\n",
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.info(
                log_format.format_status(
                    log_tag,
                    f"再起動理由をジャーナルへ記録できません: {error}。対応不要（再起動処理は継続した）",
                ),
            )
        else:
            if journal_result.returncode != 0:
                logger.info(
                    log_format.format_status(
                        log_tag,
                        "再起動理由をジャーナルへ記録できません。対応不要（再起動処理は継続した）",
                    ),
                )
    for command, timeout, label in commands:
        _raise_systemctl_failure(service_name, label, common.run_subprocess(command, timeout=timeout, tag=log_tag))
    if needs_restart:
        _restart(service_name, log_tag)
        pending.unlink(missing_ok=True)
    _report_linger_status(log_tag)
    return needs_restart


def _restart(service_name: str, log_tag: str) -> None:
    """停止と起動の終わりを`systemctl`に待たせると、長引いた時に、受け付けられなかった場合と区別できない。
    pyfltr: allow-comment(判断の理由)
    """
    command = ["systemctl", "--user", "restart", "--no-block", service_name]
    _raise_systemctl_failure(service_name, "restart", common.run_subprocess(command, timeout=30.0, tag=log_tag))
    deadline = time.monotonic() + _RESTART_WAIT_SECONDS
    control_group = ""
    while (state := _query_service(service_name, log_tag)) is None or state.job:
        control_group = state.control_group if state is not None else control_group
        if time.monotonic() >= deadline:
            _record_stall(control_group, log_tag)
            return
        time.sleep(_RESTART_POLL_SECONDS)
    if state.active in _STOPPED_STATES:
        raise SetupError(f"{service_name}が起動しません: ActiveState={state.active}")


def _record_stall(control_group: str, log_tag: str) -> None:
    lines = []
    for name in ("cpu", "io", "memory"):
        with contextlib.suppress(OSError):
            lines.append(f"/proc/pressure/{name}: {pathlib.Path('/proc/pressure', name).read_text(encoding='utf-8').strip()}")
    pids: list[str] = []
    if control_group:
        with contextlib.suppress(OSError):
            pids = (_CGROUP_ROOT / control_group.lstrip("/") / "cgroup.procs").read_text(encoding="utf-8").split()
    if pids:
        # 代表のスレッドが終わった後も、ほかのスレッドがカーネル内の待ちで残るため、スレッドごとに出す。
        # pyfltr: allow-comment(外部制約)
        listing = common.run_subprocess(
            ["ps", "-L", "-o", "pid,tid,stat,wchan:32,comm", "-p", ",".join(pids)], timeout=15.0, tag=log_tag
        )
        if listing is not None:
            lines.append(listing.stdout.rstrip())
    logger.info(
        log_format.format_status(log_tag, "再起動が長引いた時点で残るプロセスと負荷\n" + "\n".join(lines)),
        extra=log_format.LOG_ONLY,
    )


def _report_linger_status(log_tag: str) -> None:
    user = getpass.getuser()
    result = common.run_subprocess(["loginctl", "show-user", user, "--property=Linger"], timeout=15.0, tag=log_tag)
    if result is None:
        logger.warning(
            log_format.format_status(
                log_tag,
                "loginctlを実行できないためlinger状態を確認できません。"
                f"`loginctl show-user {user} --property=Linger`を手動実行する",
            ),
        )
    elif result.returncode != 0:
        logger.warning(
            log_format.format_status(
                log_tag,
                f"linger確認: 失敗 (exit {result.returncode}: {common.format_cli_error(result)})。"
                f"`loginctl show-user {user} --property=Linger`を手動実行する",
            ),
        )
    elif "Linger=no" in result.stdout:
        logger.info(
            log_format.format_status(
                log_tag,
                f"linger 無効: ログアウト中も常駐させるには `sudo loginctl enable-linger {user}` を手動実行する",
            ),
            extra=log_format.SHOW,
        )


@dataclasses.dataclass(frozen=True)
class _ServiceState:
    active: str
    restarts: int
    job: str
    control_group: str


def _query_service(service_name: str, log_tag: str) -> _ServiceState | None:
    """ホストの停滞で照会が時間切れになっただけなら、起動の失敗と区別できるよう`None`を返す。
    pyfltr: allow-comment(判断の理由)
    """
    properties = ("ActiveState", "NRestarts", "Job", "ControlGroup")
    result = common.run_subprocess(
        ["systemctl", "--user", "show", service_name, *(f"--property={name}" for name in properties)],
        timeout=15.0,
        tag=log_tag,
    )
    if result is None:
        return None
    if result.returncode != 0:
        _raise_if_user_manager_unavailable(service_name, "状態の取得", result)
        raise SetupError(f"{service_name}の状態を取得できません: {common.format_cli_error(result)}")
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    active, restarts, job, control_group = (values.get(name, "") for name in properties)
    return _ServiceState(active, int(restarts or 0), job, control_group)


def watch_start(service_name: str, log_tag: str) -> Callable[[], str | None]:
    started = _query_service(service_name, log_tag)
    before = None if started is None else started.restarts

    def failure() -> str | None:
        nonlocal before
        state = _query_service(service_name, log_tag)
        # 停止と起動の間は、起動の予約が残ったまま`failed`になる。 pyfltr: allow-comment(外部制約)
        if state is None or state.job:
            return None
        # 回数は、続いていた再起動が起動に移った時に0へ戻る。 pyfltr: allow-comment(外部制約)
        before = state.restarts if before is None else min(before, state.restarts)
        # 1回だけ落ちて次に起動することがあるため、続けて落ちるまでは待つ。 pyfltr: allow-comment(判断の理由)
        if state.active not in _STOPPED_STATES and state.restarts - before < 2:
            return None
        return f"{service_name}が起動しません: ActiveState={state.active}, NRestarts={before} から {state.restarts}"

    return failure

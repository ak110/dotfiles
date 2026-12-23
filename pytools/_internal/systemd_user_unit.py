import getpass
import logging
import os
import pathlib
import subprocess
import time

from pytools._internal import common, log_format

logger = logging.getLogger(__name__)


# `~/.local/bin`をmiseのshimより先に置き、実体を持つコマンドを優先する。  pyfltr: allow-comment
# `ExecStart`を絶対パスで書いても、起動されたプログラムが実行ファイル名で解決する  pyfltr: allow-comment
# 外部コマンドには及ばないためである。  pyfltr: allow-comment
USER_UNIT_PATH_ENVIRONMENT = (
    "Environment=PATH=%h/.local/bin:%h/.local/share/mise/shims:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
)

# restart直後はActiveStateがactivatingのため、初回観測前に待機する。
_SETTLE_SECONDS = 2.0
_POLL_SECONDS = 1.0
_ACTIVE_TIMEOUT_SECONDS = 30.0


_CONFIRM_SECONDS = 6.0


_USER_MANAGER_UNREACHABLE_MARKER = "Failed to connect to user scope bus"


class SetupError(RuntimeError):
    pass


class UserManagerUnavailableError(SetupError):
    def __init__(self, message: str, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


def _failure_message(subject: str, label: str, result: subprocess.CompletedProcess[str] | None) -> str:
    """systemctlの失敗を伝える文面を返す。捕捉した標準エラーを含める。"""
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
    """非0終了・実行失敗のsystemctlをSetupErrorへ変換する。成功なら何もしない。"""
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
    """unitを配置し、変更または停止したサービスを再起動する。

    Returns:
        実行ファイル不在で何もしなかった場合False、設定を確認した場合True。

    Raises:
        UserManagerUnavailableError: systemdのユーザーマネージャーへ接続できない場合に送出する。
        SetupError: systemctl呼び出しが失敗した場合、
            またはrestart後にサービスが常駐状態へ至らない場合に送出する。
    """
    if not executable_path.is_file():
        logger.info(
            log_format.format_status(
                log_tag,
                f"実行ファイルが未配置: {executable_path}。`update-dotfiles`を再実行して実行ファイルを配置する",
            ),
            extra=log_format.SHOW,
        )
        return False
    # 反映の途中で失敗した事実を残す。unitの内容だけを比べると、次の実行が反映済みと判定する。  pyfltr: allow-comment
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
    # is-enabledの非0はユニットの未有効を表すが、接続不能の場合はenableを試みず環境の異常として扱う。
    _raise_if_user_manager_unavailable(service_name, "有効状態の取得", enabled)
    if enabled.returncode != 0:
        commands.append((["systemctl", "--user", "enable", service_name], 15.0, "enable"))
    active = common.run_subprocess(["systemctl", "--user", "is-active", service_name], timeout=15.0, tag=log_tag)
    if active is None:
        raise SetupError(f"{service_name}の稼働状態を取得できません")
    _raise_if_user_manager_unavailable(service_name, "稼働状態の取得", active)
    needs_restart = changed or restart_needed or resumed or enabled.returncode != 0 or active.returncode != 0
    if needs_restart:
        reasons = []
        if changed:
            reasons.append("unit更新")
        if restart_needed:
            reasons.append(restart_reason)
        if resumed:
            reasons.append("前回の反映の再試行")
        if enabled.returncode != 0:
            reasons.append("初回有効化")
        if active.returncode != 0:
            reasons.append("非稼働")
        if journal_identifier is not None:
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
                        f"再起動理由をjournalへ記録できません: {error}。対応不要（再起動処理は継続した）",
                    ),
                )
            else:
                if journal_result.returncode != 0:
                    logger.info(
                        log_format.format_status(
                            log_tag,
                            "再起動理由をjournalへ記録できません。対応不要（再起動処理は継続した）",
                        ),
                    )
        commands.append((["systemctl", "--user", "restart", service_name], 30.0, "restart"))
    # systemctlの失敗は後続の常駐確認を無意味にする（旧プロセスがactiveのまま残ると
    # NRestartsも変化せず成功と誤判定するため）。失敗した時点で例外を送出して打ち切る。
    for command, timeout, label in commands:
        _raise_systemctl_failure(service_name, label, common.run_subprocess(command, timeout=timeout, tag=log_tag))
    if needs_restart:
        _wait_until_running(service_name=service_name, log_tag=log_tag)
        pending.unlink(missing_ok=True)
    _report_linger_status(log_tag)
    return True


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


def _query_service(service_name: str, log_tag: str) -> tuple[str, str]:
    result = common.run_subprocess(
        ["systemctl", "--user", "show", service_name, "--property=ActiveState", "--property=NRestarts"],
        timeout=15.0,
        tag=log_tag,
    )
    if result is None or result.returncode != 0:
        _raise_if_user_manager_unavailable(service_name, "状態の取得", result)
        raise SetupError(f"{service_name}の状態を取得できません: {common.format_cli_error(result)}")
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return values.get("ActiveState", ""), values.get("NRestarts", "")


def _wait_until_running(*, service_name: str, log_tag: str) -> None:
    time.sleep(_SETTLE_SECONDS)
    deadline = time.monotonic() + _ACTIVE_TIMEOUT_SECONDS
    while True:
        state, restarts = _query_service(service_name, log_tag)
        if state == "active":
            break
        if time.monotonic() >= deadline:
            raise SetupError(f"{service_name}が起動しません: ActiveState={state}")
        time.sleep(_POLL_SECONDS)
    time.sleep(_CONFIRM_SECONDS)
    confirmed_state, confirmed_restarts = _query_service(service_name, log_tag)
    if confirmed_state != "active" or confirmed_restarts != restarts:
        raise SetupError(
            f"{service_name}が常駐しません: ActiveState={confirmed_state}, NRestarts={restarts} から {confirmed_restarts}"
        )
    logger.info(log_format.format_status(log_tag, f"稼働確認: {service_name}"))

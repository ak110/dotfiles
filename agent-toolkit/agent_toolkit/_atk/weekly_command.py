"""`atk weekly`: 週次の作業を判定して実行し、OSのスケジューラへ定期確認を登録する。  pyfltr: allow-comment

`run`は最新の週枠で未完了の作業（メタ分析、外部情報の調査、設計の点検、画面の巡回）を前景で1件ずつ実行する。
`atk serve`の定期の判定とOSのスケジューラの両方がこの入口を呼ぶ。
週枠はClaudeの週間上限のリセットから12時間後に始まる。
判定はセッションの開始や終了時に未完了分を実行する場合と共通にする。
`install`はLinuxのsystemdユーザータイマーかWindowsのタスクスケジューラへ15分ごとの確認を登録する。以前の登録も再実行で更新する。
"""

from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import shutil
import subprocess
import sys
import time

from agent_toolkit._atk import outcome
from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
from agent_toolkit._common import file_lock, session_review, usage_settings, weekly_work
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.process_tree import run_with_timeout

UNIT_NAME = "atk-weekly"
TASK_NAME = "agent-toolkit-weekly"
CALENDAR = "*-*-* *:00/15:00"
_RESET_REFRESH_INTERVAL = 6 * 60 * 60


def build_parser(parser: argparse.ArgumentParser) -> None:
    titles = "、".join(work.title for work in weekly_work.DEFINITIONS.values())
    parser.add_argument(
        "weekly_action",
        choices=("run", "install", "uninstall"),
        help=(f"run: 有効な週次の作業（{titles}）の未完了分を実行する。install・uninstall: OSのスケジューラへの登録と解除。"),
    )
    parser.add_argument(
        "--atk-command",
        metavar="PATH",
        default=None,
        help="installで登録する`atk`の絶対パス。省略時はPATHから、プラグインの一時配置以外の`atk`を選ぶ。",
    )


def dispatch(args: argparse.Namespace) -> int:
    if args.weekly_action == "run":
        return run_due()
    if args.weekly_action == "install":
        return install(args.atk_command)
    return uninstall()


def _claude_connection():
    from agent_toolkit._atk import claude_connection  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return next(
        item for item in claude_connection.candidates("delegate").connections if item.kind in {"subscription", "inherit"}
    )


def confirm_current_account() -> bool:
    from agent_toolkit._atk import usage_refresh  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    try:
        connection = _claude_connection()
        if not usage_refresh.claude_account_matches(connection, None):
            usage_refresh.refresh_claude(connection, None)
        return True
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
        _warn_reset_unavailable(error)
        return False


def _warn_reset_unavailable(error: Exception) -> None:
    reason = redact_secrets(str(error)) or "Claudeのサブスクリプション接続が無い"
    outcome.report_warning(
        f"Claudeの週間上限を確認できないため、週次の自動起動を見送った: {reason}",
        next_action="`atk config usage --refresh`でClaudeの週間利用枠を取得してください",
    )


def _refresh_reset(now: float) -> None:
    from agent_toolkit._atk import usage_refresh  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    root = session_review.directory() / "weekly"
    root.mkdir(parents=True, exist_ok=True)
    record = root / f"claude-reset-{usage_settings.context_id()}.txt"
    with record.with_suffix(".lock").open("a+b") as lock:
        try:
            file_lock.acquire_lock(lock, blocking=False)
        except OSError:
            return
        try:
            try:
                last = float(record.read_text(encoding="utf-8"))
                if 0 <= now - last < _RESET_REFRESH_INTERVAL:
                    return
            except FileNotFoundError, ValueError:
                pass
            atomic_write(record, str(now))
            usage_refresh.refresh_claude(_claude_connection(), None)
        finally:
            file_lock.release_lock(lock)


def run_due() -> int:
    from agent_toolkit._atk import run_skill, run_skill_batch, weekly_schedule  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    now = time.time()
    enabled = tuple(work for work in weekly_schedule.WORKS if weekly_schedule.enabled(work))
    if enabled and not session_review.consultation_open():
        try:
            _refresh_reset(now)
        except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
            _warn_reset_unavailable(error)
            return 0
        if weekly_schedule.latest_scheduled_slot(datetime.datetime.fromtimestamp(now, datetime.UTC)) is None:
            outcome.report_warning(
                "Claudeの週間上限のリセット時刻を確認できないため、週次の自動起動を見送った",
                next_action="`atk config usage --refresh`でClaudeの週間利用枠を取得してください",
            )
            return 0
    due = [work for work in enabled if run_skill_batch.weekly_auto_start_due(work, now=now)]
    if not due:
        outcome.report_success("起動する週次の作業は無い（最新の週枠は完了済みか、このホストで無効）")
        return 0
    code = 0
    for work in due:
        parser = argparse.ArgumentParser()
        run_skill.build_parser(parser)
        args = parser.parse_args(["--args", work, "agent-toolkit:review-session"])
        args.scheduled = True
        result = run_skill.dispatch(args)
        code = code or result
    return code


def _stable_atk(explicit: str | None) -> pathlib.Path:
    if explicit is not None:
        path = pathlib.Path(explicit).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise ValueError(f"--atk-commandには実在する絶対パスを指定する: {explicit}")
        return path
    temporary = managed_temp_paths.temp_root_path()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        found = shutil.which("atk", path=directory)
        if found is None:
            continue
        resolved = pathlib.Path(found).resolve()
        if resolved.is_relative_to(temporary) or ("plugins" in resolved.parts and "cache" in resolved.parts):
            continue
        return pathlib.Path(found)
    raise ValueError("登録できる`atk`がPATHに無い（プラグインの一時配置だけが見つかった）")


def _systemd_directory() -> pathlib.Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(pathlib.Path.home() / ".config")
    return pathlib.Path(base) / "systemd" / "user"


def _systemd_escape(value: str) -> str:
    return value.replace("%", "%%")


def systemd_units(atk: pathlib.Path, path_value: str) -> dict[str, str]:
    quoted = '"' + _systemd_escape(str(atk)).replace("\\", "\\\\").replace('"', '\\"') + '"'
    return {
        f"{UNIT_NAME}.service": (
            "[Unit]\n"
            "Description=agent-toolkit weekly works\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f'Environment="PATH={_systemd_escape(path_value)}"\n'
            f"ExecStart={quoted} weekly run\n"
        ),
        f"{UNIT_NAME}.timer": (
            "[Unit]\n"
            "Description=Check for agent-toolkit weekly works\n\n"
            "[Timer]\n"
            f"OnCalendar={CALENDAR}\n"
            "Persistent=true\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        ),
    }


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def windows_register_script(atk: pathlib.Path) -> str:
    return (
        f"$action = New-ScheduledTaskAction -Execute {_powershell_quote(str(atk))} -Argument 'weekly run'\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        "-RepetitionInterval (New-TimeSpan -Minutes 15)\n"
        "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 12)\n"
        f"Register-ScheduledTask -TaskName {_powershell_quote(TASK_NAME)} -Action $action -Trigger $trigger "
        "-Settings $settings -Force | Out-Null\n"
    )


def _run(command: list[str]) -> None:
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"{' '.join(command[:3])} が終了{result.returncode}: {(result.stderr or result.stdout).strip()[:500]}"
        )


def install(explicit: str | None) -> int:
    try:
        atk = _stable_atk(explicit)
        if sys.platform == "win32":
            _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", windows_register_script(atk)])
            outcome.report_success(f"タスクスケジューラへ15分ごとの`{atk} weekly run`を登録した（{TASK_NAME}）")
            return 0
        directory = _systemd_directory()
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in systemd_units(atk, os.environ.get("PATH", "")).items():
            (directory / name).write_text(content, encoding="utf-8")
        _run(["systemctl", "--user", "daemon-reload"])
        _run(["systemctl", "--user", "enable", "--now", f"{UNIT_NAME}.timer"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.report_failure(
            f"週次の定時起動を登録できない: {error}",
            next_action="`--atk-command`へ更新で消えない`atk`の絶対パスを指定するか、診断の原因を直して再実行する",
        )
        return 1
    outcome.report_success(f"systemdのユーザータイマー{UNIT_NAME}.timerへ15分ごとの`{atk} weekly run`を登録した")
    return 0


def uninstall() -> int:
    try:
        if sys.platform == "win32":
            _run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"Unregister-ScheduledTask -TaskName {_powershell_quote(TASK_NAME)} -Confirm:$false",
                ]
            )
        else:
            directory = _systemd_directory()
            timer = directory / f"{UNIT_NAME}.timer"
            if timer.exists():
                _run(["systemctl", "--user", "disable", "--now", f"{UNIT_NAME}.timer"])
            for name in (f"{UNIT_NAME}.timer", f"{UNIT_NAME}.service"):
                (directory / name).unlink(missing_ok=True)
            _run(["systemctl", "--user", "daemon-reload"])
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.report_failure(f"週次の定時起動を解除できない: {error}", next_action="診断の原因を直して再実行する")
        return 1
    outcome.report_success("週次の定時起動の登録を解除した")
    return 0


SERVE_CHECK_SECONDS = 15 * 60
_SERVE_WEEKLY_UNIT = "atk-serve-weekly"
_SERVE_SUBMIT_SECONDS = 3


def _submit_user_service(
    command: list[str], root: pathlib.Path, log_path: pathlib.Path, env: dict[str, str], batch_env: str
) -> None:
    from agent_toolkit._common import plugin_environment  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    # 資格情報をunitのプロパティへ渡さない。  # pyfltr: allow-comment
    names = (
        "PATH",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        plugin_environment.RUNTIME_DATA_ENV,
    )
    submission = [
        "systemd-run",
        "--user",
        "--collect",
        f"--unit={_SERVE_WEEKLY_UNIT}",
        "--property=Type=exec",
        f"--property=UnsetEnvironment={batch_env}",
        f"--working-directory={root}",
        f"--property=StandardOutput=append:{log_path}",
        "--property=StandardError=inherit",
        *(f"--setenv={name}={env[name]}" for name in names if name in env),
        "--",
        *(argument.replace("$", "$$") for argument in command),
    ]
    try:
        result = run_with_timeout(
            submission,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_SERVE_SUBMIT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise OSError(f"systemd-runの受付結果を{_SERVE_SUBMIT_SECONDS}秒以内に確認できない") from error
    if result.returncode != 0:
        diagnostic = redact_secrets(result.stderr.strip() or result.stdout.strip())
        raise OSError(f"systemd-runが終了{result.returncode}: {diagnostic}")


class ServeLauncher:
    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None

    def launch(self) -> bool:
        from agent_toolkit._atk import orchestrator  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        from agent_toolkit._common import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
            diagnostic_process,
            plugin_environment,
            session_review,
        )

        if self._process is not None and self._process.poll() is None:
            return False
        root = pathlib.Path(__file__).resolve().parents[2]
        log_path = session_review.directory() / "weekly" / "serve-run.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = orchestrator.child_env(drop=(session_review.BATCH_ENV,))
        if sys.platform == "linux":
            env[plugin_environment.RUNTIME_DATA_ENV] = str(plugin_environment.runtime_data(env))
            command = diagnostic_process.command([sys.executable, "-m", "agent_toolkit.atk", "weekly", "run"])
            _submit_user_service(command, root, log_path, env, session_review.BATCH_ENV)
            return True
        env = plugin_environment.direct_environment(root, env)
        command = diagnostic_process.command([sys.executable, str(root / "agent_toolkit" / "atk.py"), "weekly", "run"])
        with log_path.open("ab") as log:
            self._process = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # 自身の配布物のCLIを固定の引数で起動する。
                command,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        return True

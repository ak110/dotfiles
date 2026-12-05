import argparse
import os
import pathlib
import signal
import sys
import time
from types import FrameType

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import process_loop_checks
from agent_toolkit._atk.wi import process_loop_control as control
from agent_toolkit._atk.wi import process_loop_env as env
from agent_toolkit._atk.wi import process_loop_log as log
from agent_toolkit._atk.wi import process_loop_schedule as schedule
from agent_toolkit._atk.wi import process_loop_session as session
from agent_toolkit._atk.wi import process_loop_startup as startup
from agent_toolkit._common import process_loop_session as coordinator
from agent_toolkit._common import process_tree
from agent_toolkit._common.console_title import console_title
from agent_toolkit._common.process_loop_migration import ACTIVE_HOME_ENV

_MAX_CONSECUTIVE_FAILURES = 3
_RETRY_DELAY_SECONDS = 1.0


class _StopRequested(BaseException):
    """待機中の子を回収してからシグナルによる終了を返す。"""


def _stop(signum: int, _frame: FrameType | None) -> None:

    for candidate in (signal.SIGINT, signal.SIGTERM):
        signal.signal(candidate, signal.SIG_IGN)
    wait = startup.current_wait()
    raise _StopRequested(signum, (wait.name, wait.elapsed()) if wait is not None else None)


def _run_loop(*, once: bool, no_alerts: bool, alert_interval: int, cli_subscription: bool = False) -> int:
    cwd = pathlib.Path.cwd()
    failures = 0
    previous: str | None = None
    handoff: tuple[str, pathlib.Path] | None = None
    migrated_home: str | None = None
    while not control.consume_process_loop_abort():
        request = control.read_resume_request()
        if request is not None and request.mode == "auto":
            raise ValueError(
                "再開予約に廃止済みのモードautoが指定されている。resume-cancelで取り消し、必要なら会話IDを指定する"
            )
        resume_id = request.session_id if request is not None else None
        child_env = env.child_env()
        if migrated_home is not None:
            child_env[ACTIVE_HOME_ENV] = migrated_home
        child_env[env.NO_ALERTS_ENV] = "1" if no_alerts else "0"
        child_env[env.ALERT_INTERVAL_ENV] = str(alert_interval)
        try:
            with startup.waiting("接続候補の可用性判定"):
                engine, model, effort, provider, connection = session.select_available_orchestrator(
                    session.resolve_orchestrator_specs(),
                    child_env,
                    cwd,
                    resume_session_id=resume_id,
                    subscription_only=cli_subscription,
                )
            supports_rotation = engine == "claude" or (
                engine in {"codex", "agy"} and sys.platform.startswith("linux") and sys.stdin.isatty()
            )
            rotation_predecessor = previous if supports_rotation and request is None and not once else None
            launch = argparse.Namespace(
                once=once,
                cli_subscription=cli_subscription,
                resume=resume_id,
                resume_request_id=request.request_id if request is not None else None,
                rotation_predecessor=rotation_predecessor,
            )
            if not once:
                try:
                    with startup.waiting("巡回区間の初回観測を準備"):
                        schedule.begin_segment(
                            time.time(),
                            supports_rotation=supports_rotation,
                            engine=engine,
                            preserve_integrations=resume_id is not None or rotation_predecessor is not None,
                        )
                except Exception as error:  # noqa: BLE001  # 時機の判定の失敗で巡回を止めない
                    log.append("schedule_begin_failed", error=type(error).__name__, detail=str(error))
            prompt = (
                session.build_resume_prompt(schedule=not once)
                if request is not None
                else session.build_process_loop_prompt(rotation_predecessor, handoff, schedule=not once)
            )
            normal = session.run_process_session(
                launch,
                cwd,
                prompt,
                child_env,
                orchestrator=engine,
                model=model,
                effort=effort,
                resume_pending=request is not None,
                codex_provider=provider,
                claude_connection=connection,
            )
            if supports_rotation and not once and (identifier := coordinator.identified_process_loop_session_id(child_env)):
                if reserved := log.pending_rotation(identifier, child_env):
                    handoff = identifier, reserved
                    previous = identifier
                    process_loop_checks.launch_review_batch(cwd)
                elif request is None or previous in (None, identifier):
                    previous = identifier if handoff is not None or not normal else None
        except control.ResumeChanged:
            continue
        except OSError as error:
            log.append("session_launch_failed", error=type(error).__name__, detail=str(error))
            normal = False
        finally:
            migrated_home = child_env.get(ACTIVE_HOME_ENV, migrated_home)
        if control.consume_process_loop_abort():
            return 0
        if normal:
            if once:
                return 0
            failures = 0
            continue
        failures += 1
        if once or failures >= _MAX_CONSECUTIVE_FAILURES:
            outcome.report_failure(
                f"巡回セッションが異常終了した（連続{failures}回）",
                next_action=f"診断ログ `{log.log_path()}` を確認し、原因を解消してからprocess-loopを再実行する",
            )
            return 1
        time.sleep(_RETRY_DELAY_SECONDS)
    return 0


def cmd_process_loop(args: argparse.Namespace) -> int:
    previous = {key: os.environ.get(key) for key in (env.PROCESS_LOOP_SESSION_ENV, env.PROCESS_LOOP_SESSION_ID_ENV)}
    os.environ[env.PROCESS_LOOP_SESSION_ENV] = "1"
    os.environ.pop(env.PROCESS_LOOP_SESSION_ID_ENV, None)
    try:
        with console_title("atk wi process-loop"):
            previous_signals = {signum: signal.signal(signum, _stop) for signum in (signal.SIGINT, signal.SIGTERM)}
            try:
                return _run_loop(
                    once=args.once,
                    cli_subscription=args.cli_subscription,
                    no_alerts=getattr(args, "no_alerts", False),
                    alert_interval=getattr(args, "alert_interval", env.DEFAULT_ALERT_INTERVAL),
                )
            except _StopRequested as stop:
                if (waited := stop.args[1]) is not None:
                    stage, elapsed = waited
                    print(f"起動を中断: {stage}（{elapsed:.1f}秒待機）", file=sys.stderr, flush=True)
                return 128 + int(stop.args[0])
            except process_tree.ReclaimError as error:
                outcome.report_failure(
                    f"統括CLIの子孫を回収できない（{error.context}）: {error.residual}",
                    next_action="表示されたPIDと起動コマンドを調べ、残った子孫の終了を確かめてから同じ会話を再開する",
                )
                return 1
            finally:
                for signum, handler in previous_signals.items():
                    signal.signal(signum, handler)
    finally:
        env.restore_process_loop_env(previous)

"""巡回の起動コマンドが背景で起動する点検担当・定期確認・振り返り。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import threading

from agent_toolkit._atk.wi import process_loop_log, process_loop_observe
from agent_toolkit._common import process_loop_session

_LOG_MAX_BYTES = 1_000_000


_inspection: subprocess.Popen[bytes] | None = None


_alert_checks: dict[str, subprocess.Popen[bytes]] = {}


def _spawn(arguments: list[str], cwd: pathlib.Path, log_name: str) -> subprocess.Popen[bytes]:
    from agent_toolkit._common import file_lock, windows_job  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    log_path = process_loop_session.control_root() / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_lock.rotate_if_needed(log_path, _LOG_MAX_BYTES)
    with log_path.open("ab") as log:
        child = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # 待機は呼び出し元ではなく回収スレッドが行う
            process_loop_observe.atk_command(*arguments),
            cwd=cwd,
            env=process_loop_observe.child_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    threading.Thread(target=child.wait, name="process-loop-check-reaper", daemon=True).start()
    return child


def launch_inspection(cwd: pathlib.Path) -> bool:
    """30分点検の担当を背景で起動する。前回の点検が動いていれば起動しない。  pyfltr: allow-comment"""
    global _inspection  # noqa: PLW0603  # pylint: disable=global-statement  # 起動コマンドの寿命で前回の点検を追う
    if _inspection is not None and _inspection.poll() is None:
        process_loop_log.append("inspection_skipped", pid=_inspection.pid)
        return False
    try:
        _inspection = _spawn(
            ["run-skill", "--args", "inspect", "--work-dir", str(cwd), "agent-toolkit:process-loop"],
            cwd,
            "process-loop-inspection.log",
        )
    except OSError as error:
        process_loop_log.append("inspection_launch_failed", error=type(error).__name__, detail=str(error))
        return False
    process_loop_log.append("inspection_launched", pid=_inspection.pid)
    return True


def launch_alert_checks() -> int:
    """巡回の対象ごとにCI失敗とIssue・PRの定期確認を背景で起動し、起動した件数を返す。

    対象外の登録・確認間隔・`--no-alerts`は`atk wi check-alerts --periodic`が判定するため、ここでは絞らない。
    同じ対象の前回の確認が動いていれば重ねない。  pyfltr: allow-comment
    """
    try:
        repositories = process_loop_observe.configured_repositories()
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # 設定の不備で巡回の監視を止めない
        process_loop_log.append("alert_check_skipped", error=type(error).__name__, detail=str(error))
        return 0
    launched = 0
    for worktree in dict.fromkeys(repo.worktree for repo in repositories):
        key = str(worktree)
        previous = _alert_checks.get(key)
        if previous is not None and previous.poll() is None:
            continue
        try:
            _alert_checks[key] = _spawn(
                ["wi", "check-alerts", "--periodic", "--target-repo", key], worktree, "process-loop-alerts.log"
            )
        except OSError as error:
            process_loop_log.append("alert_check_launch_failed", target=key, error=type(error).__name__, detail=str(error))
            continue
        launched += 1
    return launched


def launch_review_batch(cwd: pathlib.Path) -> bool:
    """交代の時点で前区間の振り返り（review-sessionのbatch）を背景で起動する。排他はbatchが持つ。  pyfltr: allow-comment"""
    try:
        process = _spawn(["run-skill", "--args", "batch", "agent-toolkit:review-session"], cwd, "process-loop-review.log")
    except OSError as error:
        process_loop_log.append("review_batch_launch_failed", error=type(error).__name__, detail=str(error))
        return False
    process_loop_log.append("review_batch_launched", pid=process.pid)
    return True

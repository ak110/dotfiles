"""常駐スケジューラーが背景で起動する定期確認（CI失敗とIssue・PR）と振り返り（review-sessionのbatch）。  pyfltr: allow-comment

子の終了は待たず、回収スレッドが回収する。子の出力は状態ディレクトリのログへ書く。
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import threading

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import observe
from agent_toolkit._common import file_lock, state_paths, windows_job

ALERT_CHECK_SECONDS = 1800.0
REVIEW_BATCH_SECONDS = 10800.0
_LOG_MAX_BYTES = 1_000_000


_alert_checks: dict[str, subprocess.Popen[bytes]] = {}


def _spawn(arguments: list[str], cwd: pathlib.Path, log_name: str) -> subprocess.Popen[bytes]:
    log_path = state_paths.state_dir() / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_lock.rotate_if_needed(log_path, _LOG_MAX_BYTES)
    with log_path.open("ab") as log:
        child = subprocess.Popen(  # noqa: S603  # pylint: disable=consider-using-with  # 待機は呼び出し元ではなく回収スレッドが行う
            observe.atk_command(*arguments),
            cwd=cwd,
            env=observe.child_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    threading.Thread(target=child.wait, name="process-loop-check-reaper", daemon=True).start()
    return child


def launch_alert_checks() -> int:
    """登録リポジトリの作業ツリーごとにCI失敗とIssue・PRの定期確認を背景で起動し、起動した件数を返す。

    対象外の登録と確認間隔は`atk wi check-alerts --periodic`が判定するため、ここでは絞らない。
    同じ作業ツリーの前回の確認が動いていれば重ねない。  pyfltr: allow-comment
    """
    try:
        repositories = config_settings.resolve_configured_repositories()
    except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught  # 設定の不備でスケジューラーを止めない
        print(f"定期確認を起動できない（登録リポジトリを解決できない）: {type(error).__name__}: {error}", flush=True)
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
            print(f"定期確認を起動できない（{key}）: {type(error).__name__}: {error}", flush=True)
            continue
        launched += 1
    return launched


def launch_review_batch(cwd: pathlib.Path) -> bool:
    """振り返り（review-sessionのbatch）を背景で起動する。排他はbatchが持つ。  pyfltr: allow-comment"""
    try:
        _spawn(["run-skill", "--args", "batch", "agent-toolkit:review-session"], cwd, "process-loop-review.log")
    except OSError as error:
        print(f"振り返りを起動できない: {type(error).__name__}: {error}", flush=True)
        return False
    return True

import contextlib
import os
import subprocess
import sys
import time

import update_dotfiles_process
import update_dotfiles_runtime

from pytools._internal import sync_report


def _run_worktree_stash(*arguments: str) -> subprocess.CompletedProcess[str] | None:
    launcher = update_dotfiles_runtime.SOURCE_ROOT / "libexec" / "update_dotfiles_stash.py"
    argv = [sys.executable, str(launcher), *arguments]
    title = "worktree-stash " + " ".join(arguments)
    display_title = {
        "copy": "未コミット変更の写しの作成",
        "drop": "使い終えた写しの回収",
        "sweep": "過去の写しの整理",
    }.get(arguments[0], "写しの操作")
    stage = update_dotfiles_runtime.current_stage_title
    update_dotfiles_runtime.current_stage_title = display_title
    update_dotfiles_runtime.last_stderr_tail = None
    if arguments[0] != "sweep":
        print(f"{display_title}を行っています。", flush=True)
    started_at = time.monotonic()
    update_dotfiles_runtime.logger.info("退避操作開始: %s", title)
    try:
        process = subprocess.Popen(  # noqa: S603
            argv,
            cwd=update_dotfiles_runtime.DOTFILES_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=update_dotfiles_runtime.git_env(),
        )
    except OSError as error:
        update_dotfiles_runtime.logger.exception(
            "worktree-stashの起動に失敗: worktree=%s launcher=%s", update_dotfiles_runtime.DOTFILES_ROOT, launcher
        )
        print(
            f"未コミット変更の写しの操作を開始できませんでした ({update_dotfiles_runtime.DOTFILES_ROOT}): {error}。"
            f"{launcher}の実在と読取権限を確認し、update-dotfilesを再実行してください。",
            file=sys.stderr,
        )
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"{title}: {error}")
        return None
    try:
        try:
            stdout, stderr = process.communicate(timeout=update_dotfiles_runtime.WORKTREE_STASH_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            update_dotfiles_process.kill_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=update_dotfiles_runtime.GIT_OUTPUT_RECOVERY_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            outcome = (
                "子孫プロセスを終了しました。" if arguments[0] == "sweep" else "子孫プロセスを終了して更新を中止しました。"
            )
            message = (
                f"{display_title}が{update_dotfiles_runtime.WORKTREE_STASH_TIMEOUT_SEC}秒以内に完了しなかったため、"
                f"{outcome}update-dotfiles logsで停止した操作と写しの所在を確認してください。"
            )
            update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"{stdout}\n{stderr}\n{message}")
            update_dotfiles_runtime.logger.error(
                "退避操作タイムアウト: %s duration=%.3f stdout=%s stderr=%s",
                title,
                time.monotonic() - started_at,
                stdout,
                stderr,
            )
            if stdout:
                sys.stdout.write(stdout)
            if stderr:
                sys.stderr.write(stderr)
            print(message, file=sys.stderr)
            return None
        except KeyboardInterrupt:
            update_dotfiles_process.kill_process_tree(process)
            process.wait(timeout=update_dotfiles_runtime.PROCESS_TREE_WAIT_TIMEOUT_SEC)
            raise
    finally:
        if os.name != "nt":
            with contextlib.ExitStack() as cleanup:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        cleanup.callback(stream.close)
    result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    update_dotfiles_runtime.logger.info(
        "退避操作終了: %s exit=%d duration=%.3f stdout=%s stderr=%s",
        title,
        result.returncode,
        time.monotonic() - started_at,
        stdout,
        stderr,
    )
    if result.returncode != 0:
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
            f"{title}: exit {result.returncode}\n{stdout}\n{stderr}"
        )
        if result.stdout:
            sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)
        return None
    update_dotfiles_runtime.current_stage_title = stage
    return result


def copy_worktree(label: str) -> tuple[str, str] | None:
    result = _run_worktree_stash("copy", label)
    if result is None:
        return None
    if result.stderr:
        sys.stderr.write(result.stderr)
    ref, tree = result.stdout.split()
    update_dotfiles_runtime.logger.info("未コミット変更の写し: %s", ref)
    return ref, tree


def record_git_recovery(message: str) -> None:
    update_dotfiles_runtime.logger.warning(message)
    update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
        f"{update_dotfiles_runtime.last_stderr_tail or ''}\n{message}".strip()
    )
    print(message, file=sys.stderr)


def drop_worktree(ref: str) -> bool:
    return _run_worktree_stash("drop", ref) is not None


def sweep_backups() -> bool:
    result = _run_worktree_stash("sweep")
    if result is None:
        return False
    for line in result.stdout.splitlines():
        if line.strip():
            print(line, flush=True)
    return True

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
        "save": "未コミット変更の一時保存",
        "put-back": "一時保存の途中で外れた変更の確認",
        "drop": "復元済みの一時保存データの回収",
        "sweep": "過去の退避データの整理",
    }.get(arguments[0], "退避データの保護")
    update_dotfiles_runtime.current_stage_title = title
    update_dotfiles_runtime.last_stderr_tail = None
    if arguments[0] != "sweep":
        print(f"{display_title}を行っています。", flush=True)
    started_at = time.monotonic()
    update_dotfiles_runtime.logger.info("退避操作開始: %s", title)
    # Windowsではreader threadへpipeの解放を任せ、Popen.__exit__による主スレッドのcloseを避ける。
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
            f"未コミット内容の退避操作を開始できませんでした ({update_dotfiles_runtime.DOTFILES_ROOT}): {error}。"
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
                f"{outcome}update-dotfiles logsで停止した操作と退避先を確認してください。"
            )
            update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"{stdout}\n{stderr}\n{message}")
            update_dotfiles_runtime.logger.error(
                "退避操作timeout: %s duration=%.3f stdout=%s stderr=%s", title, time.monotonic() - started_at, stdout, stderr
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
        # Windowsのreader threadがpipeを保持している場合、主スレッドのcloseも待機し得る。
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
    return result


def save_worktree(label: str) -> str | None:
    """未コミット内容を退避する。途中で止まれば、作業ツリーから外れた変更を戻してNoneを返す。

    戻す処理も時間切れで止まると、変更は退避にだけ残る。その時は退避の所在と戻し方を示す。
    pyfltr: allow-comment
    """
    result = _run_worktree_stash("save", f"--label={label}")
    if result is None:
        failure = update_dotfiles_runtime.last_stderr_tail
        if _run_worktree_stash("put-back", f"refs/worktree/{label}") is not None:
            update_dotfiles_runtime.last_stderr_tail = failure
        elif (ref := stopped_save(label)) is not None:
            record_saved_worktree(ref)
        return None
    if result.stderr:
        sys.stderr.write(result.stderr)
    ref = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if not ref.startswith("refs/worktree/"):
        print(
            "未コミット内容の退避先を取得できませんでした。git for-each-ref refs/worktree/で退避状態を確認し、"
            "未コミット内容が保護されていることを確かめてからupdate-dotfilesを再実行してください。",
            file=sys.stderr,
        )
        return None
    update_dotfiles_runtime.logger.info("未コミット内容の退避先: %s", ref)
    return ref


def stopped_save(label: str) -> str | None:
    """途中で止まったまま残っている退避のrefを返す。

    退避を記録する前に止まったか、変更を戻し終えていればNoneを返す。
    pyfltr: allow-comment
    """
    ref = f"refs/worktree/{label}"
    return ref if update_dotfiles_process.git_value("rev-parse", "--verify", "--quiet", ref) else None


def restore_worktree(ref: str) -> bool:
    restored = update_dotfiles_process.run_git_change("stash", "apply", "--index", ref)
    if restored:
        print("一時保存していた未コミット変更を復元しました。")
    else:
        record_git_recovery(
            f"未コミット内容の復元に失敗しました。未コミット内容は{ref}から復旧できます。"
            "更新担当はgit statusで適用済みの内容と競合を確認する。"
            "変更の採否がユーザーにしか決められない競合は、退避を保持したまま判断を求める。"
            f"未適用で、作業ツリーを安全に復元できる場合は、次を順に実行する: {apply_steps(ref)}"
        )
    return restored


def apply_steps(ref: str, *, branch: str | None = None) -> str:
    return "、".join([*clearing_steps(), *([f"`git switch {branch}`"] if branch else []), f"`git stash apply --index {ref}`"])


def clearing_steps() -> list[str]:
    """今の作業ツリーで別のbranchや退避へ移る前に要るコマンドを、実行する順に返す。

    `git rebase --abort`は加わった編集を捨てるため使わない。
    pyfltr: allow-comment
    """
    git_value = update_dotfiles_process.git_value
    steps = []
    if git_value("ls-files", "--unmerged"):
        steps.append("`git add --update -- :/`")
    if rebase_in_progress():
        steps.append("`git rebase --quit`")
    if git_value("status", "--porcelain=v1", "--untracked-files=all"):
        steps.append(f"`atk worktree-stash save --label=update-dotfiles-{time.time_ns()}-{os.getpid()}-left`")
    return steps


def git_path_exists(name: str) -> bool:
    path = update_dotfiles_process.git_value("rev-parse", "--git-path", name)
    return path is not None and (update_dotfiles_runtime.DOTFILES_ROOT / path).exists()


def rebase_in_progress() -> bool:
    return any(git_path_exists(name) for name in ("rebase-merge", "rebase-apply"))


def record_saved_worktree(ref: str, *, branch: str | None = None) -> None:
    record_git_recovery(
        f"未コミット内容は作業ツリーへ戻さず、{ref}に残しています。"
        f"ほかのgitが動いていないことを確かめてから、次を順に実行して復元してください: {apply_steps(ref, branch=branch)}"
    )


def record_git_recovery(message: str) -> None:
    """復元・回復の結果と次の操作を画面、永続ログ、同期結果へ残す。"""
    update_dotfiles_runtime.logger.warning(message)
    update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
        f"{update_dotfiles_runtime.last_stderr_tail or ''}\n{message}".strip()
    )
    print(message, file=sys.stderr)


def drop_restored_worktree(ref: str) -> bool:
    """復元済みの今回退避だけ回収し、失敗時も復元済み内容を変更しない。"""
    if not drop_worktree(ref):
        print(
            f"復元は成功しましたが退避の回収は未完了です: {ref}。"
            f"復元済み内容は保持しています。atk worktree-stash drop {ref}で再試行してください。",
            file=sys.stderr,
        )
        return False
    print("復元済みの一時保存データを回収しました。")
    return True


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

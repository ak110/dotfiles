import contextlib
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import psutil
import update_dotfiles_runtime
from agent_toolkit._common import network_failures, process_tree
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._git import stale_lock

from pytools._internal import sync_report


def git_timeout() -> int | None:
    """Git pullの待機上限を環境変数から返す。`0`は上限なしを表す。"""
    return parse_git_timeout(os.environ.get(update_dotfiles_runtime.GIT_TIMEOUT_ENV))


def parse_git_timeout(raw_value: str | None) -> int | None:
    if raw_value is None:
        return update_dotfiles_runtime.GIT_TIMEOUT_DEFAULT_SEC
    try:
        value = int(raw_value)
    except ValueError as error:
        raise ValueError(f"{update_dotfiles_runtime.GIT_TIMEOUT_ENV}={raw_value!r}は0以上の整数で指定してください。") from error
    if value < 0:
        raise ValueError(f"{update_dotfiles_runtime.GIT_TIMEOUT_ENV}={raw_value!r}は0以上の整数で指定してください。")
    return None if value == 0 else value


class GitReclaimError(RuntimeError):
    """更新段が起動したGitの子プロセスを回収できない。

    残ったGit操作がindexや作業ツリーを書き換え得るため、任意プラグイン更新の失敗として続行せず、
    chezmoiの適用へ進まずに更新全体を止める。
    """

    def __init__(self, message: str, *, reclaim: process_tree.ReclaimError | None = None) -> None:
        super().__init__(message)
        self.reclaim = reclaim


def kill_process_tree(
    process: subprocess.Popen[str],
    *,
    known: Iterable[psutil.Process] = (),
    pins: process_tree.ProcessIdentityPins | None = None,
) -> None:
    failure = process_tree.stop_owned_process(process, context="Git更新", known=known, pins=pins, output_open=True)
    if failure is not None:
        raise GitReclaimError(
            f"Git操作の子プロセスの回収または所有を確認できないため更新を中止しました: {failure}",
            reclaim=failure,
        ) from failure


_PULL_NETWORK_RETRIES = 3
_PULL_FIRST_DELAY = 5


@dataclass(frozen=True)
class _GitPullAttempt:
    code: int
    stderr: str = ""


def run_git_pull(
    step_no: int,
    total: int,
    *,
    timeout: float | None = update_dotfiles_runtime.GIT_TIMEOUT_DEFAULT_SEC,
    plugin: pathlib.Path | None = None,
    remote_url: str | None = None,
    original_head: str | None = None,
) -> int:
    """取得の瞬断は同じHEADでrebaseが始まっていない場合だけ再試行する。 pyfltr: allow-comment"""
    deadline = None if timeout is None else time.monotonic() + timeout

    def remaining() -> float | None:
        return None if deadline is None else deadline - time.monotonic()

    if plugin is not None:
        original_head = _retry_git_value("rev-parse", "HEAD", plugin=plugin, timeout=remaining())
    transport = _github_transport_recovery(remote_url, timeout=timeout) if plugin is None else None
    override = transport if transport and transport[0] != transport[1] else None
    pull_timeout = remaining() if transport is not None or plugin is not None else timeout
    if pull_timeout is not None and pull_timeout <= 0:
        update_dotfiles_runtime.last_stderr_tail = "Git取得の事前確認で待機予算に達しました。"
        print(update_dotfiles_runtime.last_stderr_tail, file=sys.stderr)
        return 1
    result = _run_git_pull_once(step_no, total, timeout=pull_timeout, plugin=plugin, url_override=override)
    for retry in range(1, _PULL_NETWORK_RETRIES + 1):
        if not original_head or not network_failures.is_transient_process_failure(result.code, result.stderr):
            break
        delay = _PULL_FIRST_DELAY * 2 ** (retry - 1)
        if deadline is not None and deadline - time.monotonic() <= delay:
            break
        if not _pull_can_retry(original_head, plugin, remaining):
            break
        if deadline is not None and deadline - time.monotonic() <= delay:
            break
        summary = diagnostic_excerpt(result.stderr, prefix_chars=240, collapse_whitespace=True)
        message = f"Git取得を再試行します（{retry}/{_PULL_NETWORK_RETRIES}回、{delay}秒待機）: {summary}"
        print(message, file=sys.stderr, flush=True)
        update_dotfiles_runtime.logger.warning(message)
        time.sleep(delay)
        pull_timeout = remaining()
        if (pull_timeout is not None and pull_timeout <= 0) or not _pull_can_retry(original_head, plugin, remaining):
            break
        pull_timeout = remaining()
        if pull_timeout is not None and pull_timeout <= 0:
            break
        result = _run_git_pull_once(step_no, total, timeout=pull_timeout, plugin=plugin, url_override=override)

    if plugin is None:
        return result.code
    code = result.code
    if code != 0 and ".lock" in result.stderr:
        code = _recover_plugin_pull_lock(step_no, total, plugin, result, remaining)
    return code if code != 0 else _rebase_plugin(step_no, total, plugin, remaining)


def _rebase_plugin(step_no: int, total: int, plugin: pathlib.Path, remaining: Callable[[], float | None]) -> int:
    """取得済みの上流をプラグインへ取り込む。

    自動退避は他の編集者の未commitの変更と競合しうるため使わない。取り込むcommitがなければ作業ツリーに触れず、
    未commitの変更があるときは作業ツリーとstageを変えずに失敗とする。
    pyfltr: allow-comment
    """
    behind = _retry_git_value("rev-list", "--count", "HEAD..@{upstream}", plugin=plugin, timeout=remaining())
    if behind == "0":
        return 0
    known = behind is not None and behind.isdigit()
    changes = (
        _retry_git_value("status", "--porcelain", "--untracked-files=no", plugin=plugin, timeout=remaining()) if known else None
    )
    if changes is None:
        message = f"{plugin}の上流との差分または作業ツリーの状態を確認できないため、取り込みませんでした。"
    elif changes:
        message = (
            f"{plugin}に未commitの変更があるため、上流の{behind}件のcommitを取り込みませんでした"
            "（作業ツリーは変えていません）。"
        )
    else:
        budget = remaining()
        if budget is not None and budget <= 0:
            update_dotfiles_runtime.last_stderr_tail = "Git取得の事前確認で待機予算に達しました。"
            print(update_dotfiles_runtime.last_stderr_tail, file=sys.stderr)
            return 1
        return _run_git_pull_once(step_no, total, timeout=budget, plugin=plugin, rebase=True).code
    print(message, file=sys.stderr)
    update_dotfiles_runtime.logger.warning(message)
    update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(message)
    return 1


def _retry_git_value(*arguments: str, plugin: pathlib.Path | None, timeout: float | None) -> str | None:
    if timeout is not None and timeout <= 0:
        return None
    try:
        return git_value(*arguments, plugin=plugin, timeout=timeout)
    except process_tree.ReclaimError as error:
        raise GitReclaimError(
            f"Gitの再試行可否を確認する子プロセスの回収または所有を確認できないため更新を中止しました: {error}",
            reclaim=error,
        ) from error
    except (OSError, subprocess.TimeoutExpired) as error:
        update_dotfiles_runtime.logger.warning("Git取得の再試行可否を確認できません: %s", error)
        return None


def _pull_can_retry(original_head: str, plugin: pathlib.Path | None, remaining: Callable[[], float | None]) -> bool:
    if _retry_git_value("rev-parse", "HEAD", plugin=plugin, timeout=remaining()) != original_head:
        return False
    for name in ("rebase-merge", "rebase-apply"):
        path = _retry_git_value("rev-parse", "--path-format=absolute", "--git-path", name, plugin=plugin, timeout=remaining())
        if not path:
            return False
        try:
            pathlib.Path(path).stat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _recover_plugin_pull_lock(
    step_no: int,
    total: int,
    plugin: pathlib.Path,
    result: _GitPullAttempt,
    remaining: Callable[[], float | None],
) -> int:
    budget = remaining()
    if budget is not None and budget <= 0:
        return result.code
    recovery = stale_lock.recover_after_failure(result.stderr, plugin, wait_seconds=stale_lock.lock_wait_seconds(budget))
    if recovery.retry:
        budget = remaining()
        if budget is None or budget > 0:
            return _run_git_pull_once(step_no, total, timeout=budget, plugin=plugin).code
    if recovery.diagnosis is not None:
        message = recovery.diagnosis.text(
            "update-dotfiles logsで永続ログを確認し、所有者が終了していることを確かめてから再実行してください。"
        )
        print(message, file=sys.stderr)
        update_dotfiles_runtime.logger.warning(message)
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
            f"{update_dotfiles_runtime.last_stderr_tail}\n{message}"
        )
    return result.code


def github_https_url(remote_url: str) -> str | None:
    match = re.fullmatch(r"(?:git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", remote_url)
    if match is None or any(part in {".", ".."} for part in match[1].split("/")):
        return None
    return f"https://github.com/{match[1]}"


def _github_transport_recovery(remote_url: str | None, *, timeout: float | None) -> tuple[str, str] | None:
    """非対話のGitHub SSH取得が停滞したときだけ、同じrepoのHTTPS取得を選ぶ。

    変更を始める前の読取で経路を選ぶ。pullの時間切れをそのまま再試行するとrebase途中の副作用を引き継ぐ。
    認証拒否を含む非0終了は切替対象にせず、対話端末と明示された無期限待機も維持する。
    """
    if not remote_url or timeout is None or sys.stdin.isatty():
        return None
    https = github_https_url(remote_url)
    if https is None:
        return None
    environment = update_dotfiles_runtime.git_env()
    environment["GIT_TERMINAL_PROMPT"] = "0"

    probe_timeout = min(15.0, timeout / 4)
    try:
        process = subprocess.Popen(  # noqa: S603  # 時間切れでは子孫回収を先に行う
            ["git", "-C", str(update_dotfiles_runtime.DOTFILES_ROOT), "ls-remote", remote_url, "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=environment,
        )
    except OSError as error:
        update_dotfiles_runtime.logger.warning("Git取得の事前確認を起動できません。通常の取得を試します: %s", error)
        return None
    pins = process_tree.ProcessIdentityPins()
    known = process_tree.collect_descendants(process.pid, pins=pins, include_root=True)
    try:
        try:
            process.communicate(timeout=probe_timeout)
        except subprocess.TimeoutExpired:
            kill_process_tree(process, known=known, pins=pins)
            try:
                process.communicate(timeout=update_dotfiles_runtime.GIT_OUTPUT_RECOVERY_TIMEOUT_SEC)
            except subprocess.TimeoutExpired as error:
                raise GitReclaimError(
                    "Git取得の事前確認を回収できません。update-dotfiles logsで原因を確認してください。"
                ) from error
            print("GitHub SSHの取得が停滞したため、今回の取得を同じリポジトリのHTTPSへ切り替えます。", flush=True)
            update_dotfiles_runtime.logger.warning("GitHub SSHの事前確認が時間切れ。今回の取得だけHTTPSへ切替")
            return remote_url, https
        except KeyboardInterrupt:
            kill_process_tree(process, known=known, pins=pins)
            process.wait(timeout=update_dotfiles_runtime.PROCESS_TREE_WAIT_TIMEOUT_SEC)
            raise
        return remote_url, remote_url
    finally:
        pins.close()
        if os.name != "nt":
            with contextlib.ExitStack() as cleanup:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        cleanup.callback(stream.close)


def _run_git_pull_once(
    step_no: int,
    total: int,
    *,
    timeout: float | None,
    plugin: pathlib.Path | None,
    url_override: tuple[str, str] | None = None,
    rebase: bool = False,
) -> _GitPullAttempt:
    """Git更新段を1回実行し、正常終了時の出力を標準出力へ正規化する。

    `submodule.recurse=false`は、dotfilesリポジトリがsubmoduleを持たないため不要な再帰を無効化する。
    ユーザー設定でこの再帰が有効な場合、`git pull`が`git-submodule`を起動する。`git-submodule`は
    POSIX shで実行され、PATH上の`gettext.sh`を読み込むため、そのファイルがbash専用構文を含むと
    構文エラーで終了し、更新処理が最初の工程で止まる。
    `_child_env`の`MISE_AUTO_INSTALL=0`と同じく、工程がユーザー環境の設定を引き継いで停止する経路を抑止する。

    子のセッションとプロセスグループは変更せず、SSH鍵のパスフレーズを制御端末から入力できる状態を保つ。
    `timeout=None`は待機上限を設けない。上限超過時は子を終了する前に子孫を列挙してすべて強制終了し、
    出力回収にも上限を設ける。POSIXでは回収に失敗しても呼出側が両pipeを閉じる。
    Windowsではcommunicateのreader threadが閉じるため、読み取りロックを待ち得る主スレッドのcloseは行わない。
    """
    title = "git pull" if plugin is None else f"dotfilesプラグイン {plugin.name}: git pull"
    update_dotfiles_runtime.current_stage_title = title
    update_dotfiles_runtime.last_stderr_tail = None
    if not rebase:
        print(f"=== [{step_no}/{total}] {title} ===", flush=True)
    update_dotfiles_runtime.logger.info("stage開始: %d/%d %s", step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title)
    started_at = time.monotonic()
    # Windowsではreader threadがpipeを閉じる。主スレッドでpipeのロックを待つPopen.__exit__を避ける。
    transport_options: list[str] = []
    environment = update_dotfiles_runtime.git_env() if plugin is None else update_dotfiles_runtime.child_env()
    if url_override is not None:
        original, https = url_override
        transport_options = ["-c", f"url.{https}.insteadOf={original}", "-c", "credential.helper="]
        environment["GIT_TERMINAL_PROMPT"] = "0"
    executable = "git"
    try:
        if plugin is None:
            executable = update_dotfiles_runtime.chezmoi_executable()
    except update_dotfiles_runtime.ChezmoiResolveError as error:
        update_dotfiles_runtime.logger.error(
            "stage起動失敗: %d/%d %s chezmoi解決失敗: %s", step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title, error
        )
        print(f"{title}を開始できませんでした: chezmoiの実体を解決できませんでした: {error}", file=sys.stderr)
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"{title}: chezmoiの実体を解決できません: {error}")
        return _GitPullAttempt(1)
    try:
        process = subprocess.Popen(  # noqa: S603
            [
                executable,
                "git",
                f"--source={update_dotfiles_runtime.DOTFILES_ROOT}",
                "--",
                "-c",
                "submodule.recurse=false",
                *transport_options,
                "pull",
                "--rebase",
                "--quiet",
            ]
            if plugin is None
            else [
                executable,
                "-C",
                str(plugin),
                "-c",
                "submodule.recurse=false",
                *(("rebase", "--no-autostash") if rebase else ("fetch",)),
            ],
            cwd=update_dotfiles_runtime.DOTFILES_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=environment,
        )
    except OSError as error:
        update_dotfiles_runtime.logger.exception(
            "stage起動失敗: %d/%d %s", step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title
        )
        print(f"{title}を開始できませんでした（起動した実行ファイル: {executable}）: {error}", file=sys.stderr)
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"{title}: {executable}: {error}")
        return _GitPullAttempt(1)
    pins = process_tree.ProcessIdentityPins()
    known = process_tree.collect_descendants(process.pid, pins=pins, include_root=True)
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout) if timeout is not None else process.communicate()
        except KeyboardInterrupt:
            kill_process_tree(process, known=known, pins=pins)
            process.wait(timeout=update_dotfiles_runtime.PROCESS_TREE_WAIT_TIMEOUT_SEC)
            raise
        except subprocess.TimeoutExpired:
            kill_process_tree(process, known=known, pins=pins)
            try:
                stdout, stderr = process.communicate(timeout=update_dotfiles_runtime.GIT_OUTPUT_RECOVERY_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            if stdout:
                sys.stdout.write(stdout)
            if stderr:
                sys.stderr.write(stderr)
            timeout_message = (
                f"{title}が{timeout}秒以内に完了しなかったため、子孫プロセスを終了しました。"
                f"未完了です。通信とSSH認証の問題を解消してupdate-dotfilesを再実行してください。"
                f"待機上限を延ばす場合は{update_dotfiles_runtime.GIT_TIMEOUT_ENV}へ1200（秒）を設定して再実行してください。"
            )
            print(timeout_message, file=sys.stderr)
            update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
                f"{title}\n{stdout}\n{stderr}\n{timeout_message}"
            )
            update_dotfiles_runtime.logger.error(
                "stage終了: %d/%d %s exit=1 timeout=%s duration=%.3f stdout:\n%s\nstderr:\n%s",
                step_no,
                update_dotfiles_runtime.LOG_STAGE_TOTAL,
                title,
                timeout,
                time.monotonic() - started_at,
                stdout,
                stderr,
            )
            return _GitPullAttempt(1)
        if stdout:
            sys.stdout.write(stdout)
        if stderr:
            stream = sys.stdout if process.returncode == 0 else sys.stderr
            stream.write(stderr)
            update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(stderr)
        update_dotfiles_runtime.logger.info("%s stdout:\n%s\nstderr:\n%s", title, stdout, stderr)
        if plugin is not None and process.returncode != 0:
            update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
                f"{stdout}\n{stderr}\n{title}: exit {process.returncode}"
            )
        update_dotfiles_runtime.logger.info(
            "stage終了: %d/%d %s exit=%d duration=%.3f",
            step_no,
            update_dotfiles_runtime.LOG_STAGE_TOTAL,
            title,
            process.returncode,
            time.monotonic() - started_at,
        )
        return _GitPullAttempt(process.returncode, stderr)

    finally:
        pins.close()
        if os.name != "nt":
            with contextlib.ExitStack() as cleanup:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        cleanup.callback(stream.close)


def _git_capture(
    *arguments: str, plugin: pathlib.Path | None = None, timeout: float | None = None, local_only: bool = False
) -> subprocess.CompletedProcess[str]:
    argv = ["git", "-C", str(plugin or update_dotfiles_runtime.DOTFILES_ROOT), *arguments]
    env = update_dotfiles_runtime.git_env() if plugin is None else update_dotfiles_runtime.child_env()
    if local_only:
        env["GIT_NO_LAZY_FETCH"] = "1"
        # 最初の導入で使うGit 2.34.1にはGIT_NO_LAZY_FETCHがないため、照会の子だけ転送を止める。  pyfltr: allow-comment
        env["GIT_ALLOW_PROTOCOL"] = ""
    known: list[psutil.Process] = []
    with (
        process_tree.ProcessIdentityPins() as pins,
        process_tree.process_scope(
            argv,
            known=known,
            pins=pins,
            close_streams=os.name != "nt",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=env,
        ) as process,
    ):
        try:
            stdout, stderr = process.communicate(timeout=timeout) if timeout is not None else process.communicate()
        except KeyboardInterrupt:
            kill_process_tree(process, known=known, pins=pins)
            stdout, stderr = process.communicate(timeout=update_dotfiles_runtime.GIT_OUTPUT_RECOVERY_TIMEOUT_SEC)
            update_dotfiles_runtime.logger.warning("Git操作を中断: %s stdout:\n%s\nstderr:\n%s", argv, stdout, stderr)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def git_value(
    *arguments: str,
    strip: bool = True,
    plugin: pathlib.Path | None = None,
    timeout: float | None = None,
    local_only: bool = False,
) -> str | None:
    """Gitの成功した単一値を返し、失敗時は診断を転送する。"""
    if local_only:
        result = _git_capture(*arguments, plugin=plugin, timeout=timeout, local_only=True)
    elif plugin is not None or timeout is not None:
        result = _git_capture(*arguments, plugin=plugin, timeout=timeout)
    else:
        result = _git_capture(*arguments)
    if result.returncode != 0:
        if result.stderr:
            sys.stderr.write(result.stderr)
        return None
    return result.stdout.strip() if strip else result.stdout


def run_git_change(*arguments: str) -> bool:
    """単一のGit状態変更を実行し、失敗時の診断を転送する。"""
    update_dotfiles_runtime.logger.info("Git状態変更開始: git %s", " ".join(arguments))
    result = _git_capture(*arguments)
    update_dotfiles_runtime.logger.info(
        "git %s: exit=%d stdout:\n%s\nstderr:\n%s", " ".join(arguments), result.returncode, result.stdout, result.stderr
    )
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        (sys.stdout if result.returncode == 0 else sys.stderr).write(result.stderr)
    if result.returncode != 0:
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(
            f"git {' '.join(arguments)}: exit={result.returncode}\n{result.stdout}\n{result.stderr}"
        )
    return result.returncode == 0

#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["filelock>=3.30", "platformdirs>=4.0", "psutil"]
# ///
r"""プル前にルート`mise.lock`の差分を破棄する。
`mise.lock`はコミット済みの`mise.toml`から再生成でき、更新処理のmise操作が書き戻した差分をユーザーの未コミット内容と
して保持しないためである。
dotfilesルートは本ファイルの配置（`libexec/update_dotfiles.py`）から`Path(__file__)`起点で解決する（`Path.home()`起点
は`$HOME`と実チェックアウト先の不一致を招くため使わない）。
agent-toolkitの共有依存環境は、dotfiles自身のGit更新の直後に主チェックアウトの
`agent-toolkit/scripts/launch.py --prepare`で準備する。
依存の固定内容（`agent-toolkit/scripts/launch.py.lock`）が変わる更新では、準備までの間に起動した主チェックアウトの`atk`が依
存環境の未準備で終了するため、コードを切り替える段の直後に準備して、その間隔を`chezmoi apply`の所要より短くする。
pyfltr: allow-comment(判断の理由)
"""

import argparse
import contextlib
import dataclasses
import io
import logging
import os
import pathlib
import re
import subprocess
import sys
import time
from collections.abc import Generator
from typing import NotRequired, TypedDict

import filelock

SOURCE_ROOT = pathlib.Path(__file__).resolve().parent.parent

if __name__ == "__main__":
    sys.path.insert(0, str(SOURCE_ROOT))
    sys.path.insert(0, str(SOURCE_ROOT / "agent-toolkit"))
    sys.path.insert(0, str(SOURCE_ROOT / "libexec"))
    from update_script_run import restore_stderr

    restore_stderr()

import update_dotfiles_git  # noqa: E402
import update_dotfiles_job  # noqa: E402
import update_dotfiles_process  # noqa: E402
import update_dotfiles_runtime  # noqa: E402
import update_dotfiles_stages  # noqa: E402
import update_stopped_services  # noqa: E402
from agent_toolkit._common import dotfiles_mode, host_homes, native_launch, process_tree  # noqa: E402
from update_dotfiles_process import run_git_pull  # noqa: E402
from update_dotfiles_runtime import child_env  # noqa: E402

from pytools._internal import sync_report, update_log  # noqa: E402

# `agent-toolkit/agent_toolkit/_atk/loop/dotfiles_update.py`の`_REQUEST_ENV`と同じ名前。 pyfltr: allow-comment(連動先)
_REQUEST_ENV = "UPDATE_DOTFILES_REQUEST_ID"
_REQUEST_ID = re.compile(r"[0-9a-f]{32}")
_START_MESSAGE = "update-dotfiles開始: "

_LOCAL_SKILL_REFERENCE = re.compile(r"(?<![\w-])(?<!plugin:)(agent-toolkit|agent-basics):([A-Za-z0-9_-]+)", re.ASCII)


def _warn_missing_local_skill_references(root: pathlib.Path) -> None:
    providers = {plugin: root / plugin / "skills" for plugin in ("agent-toolkit", "agent-basics")}
    for source in sorted((root / "plugins").glob("*/.chezmoi-source")):
        if source.is_symlink() or source.parent.is_symlink():
            continue
        for path in sorted(source.rglob("*")):
            if not path.name.endswith((".md", ".md.tmpl")) or path.is_symlink() or not path.is_file():
                continue
            try:
                lines = path.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, UnicodeError) as error:
                update_dotfiles_runtime.logger.warning("ローカルプラグインの文書を確認できない: %r（%s）", str(path), error)
                continue
            for number, line in enumerate(lines, 1):
                for plugin, skill in dict.fromkeys(_LOCAL_SKILL_REFERENCE.findall(line)):
                    provider = providers[plugin]
                    if provider.is_dir() and not (provider / skill / "SKILL.md").is_file():
                        message = (
                            f"{str(path)!r}:{number}: スキル {plugin}:{skill} は配布元に無い。"
                            "ローカルプラグインの文書の参照を確かめてください。"
                        )
                        if update_dotfiles_runtime.persistent_log is not None:
                            update_dotfiles_runtime.logger.warning("%s", message)
                        print(message, file=sys.stderr)


class _Redirect(TypedDict):
    stdout: NotRequired[int]
    stderr: NotRequired[int]
    encoding: NotRequired[str]
    errors: NotRequired[str]


def _run_step(
    step_no: int,
    total: int,
    title: str,
    argv: list[str],
    *,
    capture: bool = False,
    capture_stderr: bool = False,
    show_heading: bool = True,
    log_step_no: int | None = None,
    timeout: float | None = None,
    pass_deadline: bool = False,
) -> tuple[int, str]:
    update_dotfiles_runtime.current_stage_title = title
    update_dotfiles_runtime.last_stderr_tail = None
    log_step_no = step_no if log_step_no is None else log_step_no
    if show_heading:
        print(f"=== [{step_no}/{total}] {title} ===", flush=True)
    update_dotfiles_runtime.logger.info("stage開始: %d/%d %s", log_step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title)
    started_at = time.monotonic()
    try:
        if argv[0] == "chezmoi":
            argv = [update_dotfiles_runtime.chezmoi_executable(), *argv[1:]]
        env = update_dotfiles_runtime.child_env()
        if pass_deadline and timeout is not None:
            env["UPDATE_DOTFILES_STAGE_DEADLINE"] = str(time.time() + timeout)
        redirect: _Redirect = {}
        if capture or capture_stderr:
            redirect["stderr"] = subprocess.PIPE
            redirect["encoding"] = "utf-8"
            redirect["errors"] = "replace"
        if capture:
            redirect["stdout"] = subprocess.PIPE
        result = process_tree.run_with_timeout(
            argv,
            cwd=update_dotfiles_runtime.DOTFILES_ROOT,
            check=False,
            env=env,
            timeout=timeout,
            **redirect,
        )
        returncode = result.returncode
        stdout = (result.stdout or "") if capture else ""
        output_tail = (result.stderr or "") if capture or capture_stderr else ""
        if output_tail:
            sys.stderr.write(output_tail)
    except subprocess.TimeoutExpired:
        message = (
            f"{title}が{timeout}秒以内に完了しなかったため、子孫プロセスを終了しました。"
            "未完了です。原因（通信の停止、入力待ちなど）を解消してupdate-dotfilesを再実行してください。"
        )
        update_dotfiles_runtime.logger.error(
            "stage時間切れ: %d/%d %s timeout=%s", log_step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title, timeout
        )
        print(message, file=sys.stderr)
        update_dotfiles_runtime.last_step_timed_out = True
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(message)
        return 1, ""
    except process_tree.ReclaimError as error:
        raise update_dotfiles_process.GitReclaimError(str(error)) from error
    except update_dotfiles_runtime.ChezmoiResolveError as error:
        update_dotfiles_runtime.logger.error(
            "stage起動失敗: %d/%d %s chezmoi解決失敗: %s", log_step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title, error
        )
        print(f"{title}を開始できませんでした: chezmoiの実体を解決できませんでした: {error}", file=sys.stderr)
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(f"chezmoiの実体を解決できません: {error}")
        return 1, ""
    except OSError as error:
        update_dotfiles_runtime.logger.exception(
            "stage起動失敗: %d/%d %s", log_step_no, update_dotfiles_runtime.LOG_STAGE_TOTAL, title
        )
        print(
            f"{title}を開始できませんでした（起動した実行ファイル: {argv[0]}）: {error}",
            file=sys.stderr,
        )
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(str(error))
        return 1, ""
    update_dotfiles_runtime.logger.info(
        "stage終了: %d/%d %s exit=%d duration=%.3f",
        log_step_no,
        update_dotfiles_runtime.LOG_STAGE_TOTAL,
        title,
        returncode,
        time.monotonic() - started_at,
    )
    if output_tail:
        update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(output_tail)
    return returncode, stdout


def _prepare_agent_toolkit_environment(total: int, *, timeout: float | None = None) -> None:
    title = "agent-toolkitの共有依存環境の準備"
    if dotfiles_mode.is_minimal():
        update_dotfiles_runtime.logger.info("%s: minimalのため省略（agent-toolkitを導入しない）", title)
        return
    plugin_root = update_dotfiles_runtime.DOTFILES_ROOT / "agent-toolkit"
    argv = native_launch.launch_tool_command(plugin_root, "--prepare", "agent_toolkit/atk.py")
    returncode, _ = _run_step(
        1,
        total,
        title,
        argv,
        capture=True,
        show_heading=False,
        timeout=timeout,
    )
    if returncode != 0:
        update_dotfiles_runtime.continue_after_failure(
            title,
            "後段のpost-applyのウォームアップが同じ準備を再試行する。続けて失敗する場合は"
            "`update-dotfiles`を再実行してウォームアップの診断を確かめてください。",
            update_dotfiles_runtime.last_stderr_tail,
        )


def _filter_apply_pending(status_output: str) -> list[str]:
    """1列目=前回chezmoiが書いた状態vs現在のdestination実ファイル、2列目=現在の実ファイルvsターゲット状態（＝これから
    applyで起きる変更）。 pyfltr: allow-comment(外部制約)
    """
    return [line for line in status_output.splitlines() if len(line) > 1 and line[1] != " "]


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="dotfilesを取得し、chezmoiで反映する")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["logs", "job"],
        help="logs: 直近1回の更新実行の保存ログを表示する。job: Codexから始めた更新の出力と終了状態を取得する",
    )
    parser.add_argument("job_id", nargs="?", help="jobで取得する更新のID。省略するとこの会話が最後に始めた更新")
    parser.add_argument("--request", help="logsで、直近1回の代わりに、この依頼番号で始めた更新だけを表示する")
    parser.add_argument("--mode", choices=dotfiles_mode.MODES, help="導入モードを保存して適用する")
    parser.add_argument(
        "--prune", action="store_true", help="自動更新でも前回の完了時刻によらずキャッシュと古いセッションを整理する"
    )
    parser.add_argument("--no-sudo", action="store_true", help="管理一時資源の回収でsudoやUACを使わない")
    parser.add_argument(
        "--published-head",
        help=(
            "取得済みの追跡先に含まれる検収済みコミットの完全OIDまでfast-forwardし、それより後のコミットは取り込まない。"
            "HEADが先行していればHEADを保ち、プラグインの配布物をこのOIDの内容から作る。"
            "公開中の配布物がこのOIDより新しければ作り直さない。プルは行わない。"
        ),
    )
    args = parser.parse_args([] if argv is None else argv)
    if args.published_head is not None and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.published_head):
        parser.error("--published-headには取得・検収済みの完全OIDを指定してください")
    if args.request is not None and args.command != "logs":
        parser.error("--requestはlogsと一緒に指定してください")
    if args.command != "job" and args.job_id is not None:
        parser.error(f"余分な引数です: {args.job_id}")
    return args


def _show_logs(request: str | None = None) -> int:
    requested_id: str | None = None
    records: list[tuple[str, str]] = []
    run_id = ""
    paths = update_log.generations(update_dotfiles_runtime.LOG_PATH, update_log.BACKUP_COUNT)
    for path in reversed(paths):
        try:
            with path.open(encoding="utf-8") as log_file:
                for line in log_file:
                    match = update_log.RECORD_HEADER.match(line)
                    if match is not None:
                        run_id = match[1]
                        message = line[match.end() :].rstrip("\n")
                        if request and message.startswith(_START_MESSAGE) and message.endswith(f" request={request}"):
                            requested_id = run_id
                    records.append((run_id, line))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as error:
            print(
                f"保存ログを読み取れませんでした: {path}: {error}。"
                "このファイルの読取権限を付与し、文字コードの問題があれば元ファイルを退避してUTF-8で保存し直してから"
                "update-dotfiles logsを再実行してください。",
                file=sys.stderr,
            )
            return 1

    if request is not None:
        if requested_id is None:
            print(f"依頼番号{request}の更新の開始記録が保存ログにありません。", file=sys.stderr)
            return 1
        sys.stdout.writelines(line for identifier, line in records if identifier == requested_id)
        return 0
    update_ids = {identifier for identifier, _ in records if re.fullmatch(r"\d+-\d+", identifier)}
    if not update_ids:
        print("保存済みの更新ログはありません。")
        return 0
    latest_id = max(update_ids, key=lambda identifier: tuple(map(int, identifier.split("-"))))
    for identifier, line in records:
        if identifier == latest_id:
            sys.stdout.write(line)
    return 0


@dataclasses.dataclass
class _Context:
    args: argparse.Namespace
    total: int
    git_timeout: int | None


def _runners(context: _Context) -> dict[str, update_dotfiles_stages.Runner]:

    def git_update(_stage: update_dotfiles_stages.Stage) -> int:
        if context.args.published_head is not None:
            return update_dotfiles_git.update_git_with_recovery(
                1, context.total, timeout=context.git_timeout, published_head=context.args.published_head
            )
        return update_dotfiles_git.update_git_with_recovery(1, context.total, timeout=context.git_timeout)

    def prepare_environment(stage: update_dotfiles_stages.Stage) -> int:
        _prepare_agent_toolkit_environment(context.total, timeout=stage.timeout_sec)
        return 0

    def plugin_pulls(_stage: update_dotfiles_stages.Stage) -> int:
        plugins_root = update_dotfiles_runtime.DOTFILES_ROOT / "plugins"
        plugins = sorted(plugins_root.iterdir(), key=lambda path: path.name) if plugins_root.exists() else []
        for plugin in plugins:
            if plugin.is_dir() and (plugin / ".git").exists():
                returncode = update_dotfiles_process.run_git_pull(1, context.total, timeout=context.git_timeout, plugin=plugin)
                if returncode != 0:
                    update_dotfiles_runtime.continue_after_failure(
                        update_dotfiles_runtime.current_stage_title or f"dotfilesプラグイン {plugin.name}: git pull",
                        "直前のエラー出力で原因を確かめ、接続・認証・上流の未設定・リベースの競合ならその原因を解消してください。"
                        f"未コミットの変更が原因なら、{plugin}で git status --short を実行し、持ち主がコミット・プッシュした後"
                        "（自分の変更ならコミットした後）に update-dotfiles を再実行してください。",
                        update_dotfiles_runtime.last_stderr_tail,
                    )
        return 0

    def chezmoi_init(stage: update_dotfiles_stages.Stage) -> int:
        return _run_step(
            2,
            context.total,
            stage.name,
            ["chezmoi", "init", f"--source={update_dotfiles_runtime.DOTFILES_ROOT}"],
            capture_stderr=True,
            timeout=stage.timeout_sec,
        )[0]

    def chezmoi_status(stage: update_dotfiles_stages.Stage) -> int:
        returncode, status_output = _run_step(
            3, context.total, stage.name, ["chezmoi", "status", "-x", "scripts"], capture=True, timeout=stage.timeout_sec
        )
        if returncode != 0:
            update_dotfiles_runtime.continue_after_failure(
                stage.name,
                "表示専用の段であり、chezmoi applyは続けます。chezmoi statusを単独で実行して原因を確かめてください。",
                update_dotfiles_runtime.last_stderr_tail,
            )
        for line in _filter_apply_pending(status_output):
            print(line)
        return 0

    def chezmoi_diff(stage: update_dotfiles_stages.Stage) -> int:
        returncode, diff_output = _run_step(
            4,
            context.total,
            stage.name,
            ["chezmoi", "diff", "--no-pager"],
            capture=True,
            show_heading=False,
            timeout=stage.timeout_sec,
        )
        update_dotfiles_runtime.logger.info("chezmoi diffの出力:\n%s", diff_output)
        if returncode != 0:
            update_dotfiles_runtime.continue_after_failure(
                stage.name,
                "差分の記録だけの段であり、chezmoi applyは続けます。chezmoi diffを単独で実行して原因を確かめてください。",
                update_dotfiles_runtime.last_stderr_tail,
            )
        return 0

    def chezmoi_apply(stage: update_dotfiles_stages.Stage) -> int:
        timeout = stage.timeout_sec
        claude = host_homes.configured_claude_dir()
        if claude is not None:
            started = time.monotonic()
            claude.mkdir(parents=True, exist_ok=True)
            source = update_dotfiles_runtime.DOTFILES_ROOT / ".chezmoi-source" / "dot_claude"
            code, _ = _run_step(
                context.total,
                context.total,
                stage.name,
                ["chezmoi", "apply", "--force", f"--source={source}", f"--destination={claude}"],
                log_step_no=update_dotfiles_runtime.LOG_STAGE_TOTAL,
                timeout=timeout,
                show_heading=False,
            )
            if code:
                return code
            if timeout is not None:
                timeout = max(0, timeout - (time.monotonic() - started))
        returncode, _ = _run_step(
            context.total,
            context.total,
            stage.name,
            ["chezmoi", "apply", "--force"],
            log_step_no=update_dotfiles_runtime.LOG_STAGE_TOTAL,
            timeout=timeout,
            pass_deadline=True,
        )
        if returncode == 0:
            _warn_missing_local_skill_references(update_dotfiles_runtime.DOTFILES_ROOT)
        return returncode

    runners = {
        "dotfiles自身のGit更新": git_update,
        "agent-toolkitの共有依存環境の準備": prepare_environment,
        "dotfilesプラグインのgit pull": plugin_pulls,
        "chezmoi init (テンプレート再展開)": chezmoi_init,
        "chezmoi status (apply予定のファイル)": chezmoi_status,
        "chezmoi diff (上書き前の差分)": chezmoi_diff,
        "chezmoi apply (post-apply実行)": chezmoi_apply,
    }
    return runners


def _run_post_update(no_sudo: bool) -> int:
    if not sys.stdin.isatty() or os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") == "1":
        return 0
    script = update_dotfiles_runtime.DOTFILES_ROOT / "libexec" / "update_dotfiles.py"
    argv = [os.environ.get("UV") or "uv", "run", "--no-project", "--script", str(script), "_post-update"]
    if no_sudo:
        argv.append("--no-sudo")
    returncode, _ = _run_step(
        update_dotfiles_runtime.LOG_STAGE_TOTAL,
        update_dotfiles_runtime.LOG_STAGE_TOTAL,
        "管理一時資源の回収",
        argv,
        capture_stderr=True,
        show_heading=False,
    )
    return returncode


def _post_update(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-sudo", action="store_true")
    args = parser.parse_args(argv)
    from agent_toolkit._atk.managed_temp.elevation import sweep_interactively  # noqa: PLC0415

    run_id = os.environ.get("UPDATE_DOTFILES_RUN_ID")
    log = update_dotfiles_runtime.configure_persistent_log(run_id) if run_id else contextlib.nullcontext()
    with log as handler:
        if handler is None:
            logging.basicConfig(level=logging.INFO, format="%(message)s")
        sweep_interactively(no_sudo=args.no_sudo, logger=update_dotfiles_runtime.logger)
    return 0


@contextlib.contextmanager
def _acquire_update_lock() -> Generator[None]:
    lock = filelock.FileLock(str(update_dotfiles_runtime.LOCK_PATH), preserve_lock_file=True)
    try:
        lock.acquire(timeout=0)
    except filelock.Timeout:
        print(
            f"他のupdate-dotfilesの完了を待っています（最大{update_dotfiles_runtime.LOCK_TIMEOUT_SEC:.0f}秒）。",
            file=sys.stderr,
            flush=True,
        )
        lock.acquire(timeout=update_dotfiles_runtime.LOCK_TIMEOUT_SEC)
    try:
        yield
    finally:
        lock.release()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "logs":
        return _show_logs(args.request)
    if args.command == "job":
        return update_dotfiles_job.main(["job", *([args.job_id] if args.job_id else [])])
    # 子が起動した別の更新へ、この回の依頼番号を引き継がない。 pyfltr: allow-comment(判断の理由)
    request = os.environ.pop(_REQUEST_ENV, "")
    request_note = f" request={request}" if _REQUEST_ID.fullmatch(request) else ""
    update_dotfiles_runtime.current_run_id = f"{time.time_ns()}-{os.getpid()}"
    update_dotfiles_runtime.published_head = args.published_head
    update_dotfiles_runtime.force_prune = args.prune
    update_dotfiles_runtime.current_stage_title = None
    update_dotfiles_runtime.last_stderr_tail = None
    update_dotfiles_runtime.continued_failures.clear()
    with contextlib.ExitStack() as cleanup:
        try:
            log_handler = cleanup.enter_context(
                update_dotfiles_runtime.configure_persistent_log(update_dotfiles_runtime.current_run_id)
            )
        except Exception as error:  # noqa: BLE001 -- ログの未知の障害でも配備を妨げない。
            print(f"永続ログの開始に失敗しました: {error}", file=sys.stderr)
            log_handler = None
        try:
            update_dotfiles_runtime.logger.info(
                "%sroot=%s%s", _START_MESSAGE, update_dotfiles_runtime.DOTFILES_ROOT, request_note
            )
            update_dotfiles_runtime.log_host_load("開始時")
            if log_handler is None:
                update_dotfiles_runtime.continue_after_failure(
                    "永続ログの開始",
                    f"{update_dotfiles_runtime.LOG_PATH.parent}の書込権限と空き容量を確認してください。",
                    "永続ログを開始できない",
                )
            try:
                git_timeout = update_dotfiles_process.git_timeout()
            except Exception as error:  # noqa: BLE001 -- 不明な設定読取失敗も安全に中断して結果を保存する。
                update_dotfiles_runtime.logger.error("gitのタイムアウト設定が不正: %s", error)
                print(error, file=sys.stderr)
                update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(str(error))
                return update_dotfiles_runtime.finish(2)
            total = 4
            lock_dir = update_dotfiles_runtime.LOCK_PATH.parent
            lock_dir.mkdir(parents=True, exist_ok=True)
            try:
                with _acquire_update_lock():
                    sync_report.write_start(update_dotfiles_runtime.current_run_id, sync_report.now_text())
                    dotfiles_mode.select(args.mode)
                    returncode = update_dotfiles_stages.run_stages(
                        _runners(_Context(args=args, total=total, git_timeout=git_timeout)),
                        fatal=(update_dotfiles_process.GitReclaimError,),
                    )
                    if returncode != 0:
                        return update_dotfiles_runtime.finish(returncode)
                    returncode = _run_post_update(args.no_sudo)
                    if returncode != 0:
                        return update_dotfiles_runtime.finish(returncode)
            except KeyboardInterrupt:
                title = update_dotfiles_runtime.current_stage_title or "update-dotfiles"
                message = f"{title}を中断しました。未完了です。"
                if update_dotfiles_runtime.persistent_log is not None:
                    print(message, file=sys.stderr)
                update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(message)
                return update_dotfiles_runtime.finish(130)
            except update_dotfiles_process.GitReclaimError as error:
                update_dotfiles_runtime.logger.exception("Git子プロセスの回収失敗")
                print(str(error), file=sys.stderr)
                update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(str(error))
                return update_dotfiles_runtime.finish(1)
            except filelock.Timeout:
                update_dotfiles_runtime.logger.exception("update-dotfilesロック取得失敗")
                lock_message = (
                    f"ロック取得に失敗しました（{update_dotfiles_runtime.LOCK_TIMEOUT_SEC:.0f}秒待機後もタイムアウト）。"
                    "他のupdate-dotfiles実行の完了を待って再実行してください。"
                )
                print(lock_message, file=sys.stderr)
                update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(lock_message)
                return update_dotfiles_runtime.finish(1)
            except process_tree.ReclaimError:
                raise
            except Exception as error:  # noqa: BLE001 -- ロックの未知の失敗でも未確定の配備へ進まず結果を残す。
                update_dotfiles_runtime.last_stderr_tail = sync_report.truncate_tail(str(error))
                print(f"更新ロックを取得・解放できませんでした: {error}", file=sys.stderr)
                return update_dotfiles_runtime.finish(1)
            return update_dotfiles_runtime.finish(0)
        finally:
            update_stopped_services.resume(process_tree.run_with_timeout)
            update_dotfiles_runtime.current_run_id = None
            update_dotfiles_runtime.published_head = None
            update_dotfiles_runtime.force_prune = False
            update_dotfiles_runtime.current_stage_title = None
            update_dotfiles_runtime.last_stderr_tail = None
            update_dotfiles_runtime.continued_failures.clear()


if __name__ == "__main__":
    for output_stream in (sys.stdout, sys.stderr):
        if isinstance(output_stream, io.TextIOWrapper):
            output_stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:2] == ["_post-update"]:
        raise SystemExit(_post_update(sys.argv[2:]))
    raise SystemExit(main(sys.argv[1:]))


__all__ = ["child_env", "run_git_pull"]

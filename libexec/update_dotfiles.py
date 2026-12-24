#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["filelock>=3.30", "platformdirs>=4.0", "psutil"]
# ///
r"""dotfilesリポジトリを最新化するPEP 723スクリプト。

`chezmoi git pull --rebase` → Git管理のdotfilesプラグインを名前順にpull → `chezmoi init`（テンプレート再展開） →
`chezmoi status`（apply予定ファイルの表示） → `chezmoi diff --no-pager` →
`chezmoi apply --force`を、プロセス間排他ロック下で直列実行する。
画面には4段の進捗を示し、diffの詳細は永続ログへ記録する。
pull前にルート`mise.lock`の差分を破棄する。`mise.lock`はコミット済みの`mise.toml`から
再生成でき、更新処理のmise操作が書き戻した差分をユーザーの未コミット内容として保持しないためである。
それ以外の未コミット内容は退避してpull後に復元する。
pullまたは退避復元が競合した場合は、元HEADと未コミット内容を専用参照へ保存し、
設定済み上流へ作業branchを合わせて更新を継続する。

複数の`update-dotfiles`起動（`atk wi process-loop`の複数常駐・手動実行との重複等）が
同時に`git pull`・`chezmoi apply`を実行するとpullとファイル操作の競合を招くため、
`filelock`でプロセス間直列化する。ロック取得に失敗（タイムアウト）した場合は
exit code 1で終了し、他プロセスの完了を待って再実行するよう促す。

薄いランチャー`bin/update-dotfiles`・`bin/update-dotfiles.cmd`から
`uv run --no-project --script`形式で起動される。dotfilesルートは本ファイルの配置
（`libexec/update_dotfiles.py`）から`Path(__file__)`起点で解決する
（`Path.home()`起点は`$HOME`と実チェックアウト先の不一致を招くため使わない）。

各段は、後続の段の前提になる段と、失敗しても後続の段の前提を壊さない段に分ける。
前提になる段は、ロックの取得、git timeout設定の検証、dotfiles自身のGit更新（所有の確認・index管理・
退避・pull・競合回復）、`chezmoi init`、`chezmoi apply`であり、失敗したexit codeをそのまま伝播して以降の段を実行しない。
ソースの状態が不確定なまま`chezmoi init`・`chezmoi apply`へ進むと不確定な内容を配備するためである。
前提を壊さない段は、失敗を記録して後続の段を続け、全段の実行後に失敗した段と次の操作の一覧を標準エラーへ表示して終了コード1で終える。
該当する段は、過去の退避データの整理（過去の退避は変更されず残り、今回の退避は別の参照へ保存される）、
`mise.lock`の差分の破棄（破棄できなかった差分は未コミット内容として退避・復元される）、
`plugins/`配下の各リポジトリのpull、agent-toolkitの共有依存環境の準備（後段のpost-applyのウォームアップが再試行する）、
`chezmoi status`（表示専用）、`chezmoi diff`（表示と記録専用）、
永続ログの開始（開始できない場合は標準出力・標準エラーだけで続ける）である。
段を追加するときは、失敗した状態で後続の段へ進むと不確定な内容を配備するかで分類する。
Gitが進捗を標準エラー出力へ書く場合も、Git更新段が正常終了した場合は
`update-dotfiles`の標準出力へ転送する。失敗時はGitの標準エラー出力を維持する。
各段のサブプロセスへ`MISE_AUTO_INSTALL=0`を渡し、miseのshimが呼び出したコマンドと
無関係なツールを自動導入して更新処理を停止させる経路を抑止する。親プロセスの
仮想環境は子へ引き継がず、各工程が自身の設定から環境を解決する。
取得したchezmoi出力は、プラットフォームのロケール設定が決める文字コードによらずUTF-8として厳格にデコードする。
git pull工程は`UPDATE_DOTFILES_GIT_TIMEOUT_SEC`秒で打ち切る。未設定時は600秒、
`0`は上限なしとし、負数または整数でない値は終了コード2で拒否する。

agent-toolkitの共有依存環境は、dotfiles自身のGit更新の直後に主checkoutの`agent-toolkit/scripts/launch.py --prepare`で準備する。
依存の固定内容（`agent-toolkit/scripts/launch.py.lock`）が変わる更新では、準備までの間に起動した主checkoutの`atk`が依存環境の未準備で
終了するため、コードを切り替える段の直後に準備して、その間隔を`chezmoi apply`の所要より短くする。

実行の開始時と終了時に、同期結果を`pytools/_internal/sync_report.py`が定める構造化ファイルへ記録する。
次に起動するコーディングエージェントが、失敗した段と標準エラーの末尾からAWIの処理を
完遂できるかを判定するための記録であり、失敗の内容を人間の目視に頼らず残す。
`chezmoi init`は標準出力を継承し、標準エラーを終了後に表示して診断に残す。
`chezmoi apply`は両ストリームを継承する。
この2段の同期結果には終了コードを残し、post-applyの詳細はpost-apply自身の記録と永続ログで確認する。

共有Codex daemonは稼働したままにし、更新に再起動が要る場合は後処理で案内する。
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
from agent_toolkit._common import dotfiles_mode, native_launch, process_tree  # noqa: E402
from update_dotfiles_process import run_git_pull  # noqa: E402
from update_dotfiles_runtime import child_env  # noqa: E402

from pytools._internal import sync_report, update_log  # noqa: E402

_LOCAL_SKILL_REFERENCE = re.compile(r"(?<![\w-])(?<!plugin:)(agent-toolkit|agent-basics):([A-Za-z0-9_-]+)")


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
    """1段を実行し、画面と診断ログへそれぞれの段番号を記録する。

    `timeout`秒を超えた場合は、実行中に控えた子孫プロセスも含めて終了し、失敗（終了コード1）として返す。
    `pass_deadline=True`では、その打ち切りの時刻を子へ環境変数で渡す。  pyfltr: allow-comment

    取得を指定しないストリームは子へ継承する。
    `capture_stderr=True`では標準エラーだけを取得し、段の終了後に親の標準エラーへ転送する。
    `capture=True`時は標準出力を文字列で返し、標準エラーは段の終了後に親の標準エラーへ転送する。
    """
    update_dotfiles_runtime.current_stage_title = title
    update_dotfiles_runtime.last_stderr_tail = None
    log_step_no = step_no if log_step_no is None else log_step_no
    if show_heading:
        # 子の出力より前に並ぶよう、見出しを子プロセスの起動前に書き込む。
        # 端末以外（サービスのjournal、ファイル）への出力はブロックバッファで、flushしないと見出しが後段の出力より後に並ぶ。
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
    """主checkoutのatkが使う共有依存環境を、Git更新の直後に準備する。失敗は記録して後続の段を続ける。

    minimalはagent-toolkitを導入せず、更新後の整理が共有依存環境を削除するため準備しない。
    """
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
    """`chezmoi status`出力から2列目（apply予定を表す列）が空白以外の行のみ抽出する。

    `chezmoi status`は2列構成。1列目=前回chezmoiが書いた状態vs現在のdestination実ファイル、
    2列目=現在の実ファイルvsターゲット状態（＝これからapplyで起きる変更）。
    2文字未満の行はスライスが空文字列を返すため常に対象外とする。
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
    parser.add_argument("--mode", choices=dotfiles_mode.MODES, help="導入モードを保存して適用する")
    parser.add_argument("--prune", action="store_true", help="互換入力。不要ツールとキャッシュは通常更新でも整理する")
    parser.add_argument("--no-sudo", action="store_true", help="管理一時資源の回収でsudoやUACを使わない")
    parser.add_argument(
        "--published-head",
        help=(
            "取得済みの追跡先に含まれる検収済みcommitの完全OIDまでfast-forwardし、それより後のcommitは取り込まない。"
            "HEADが先行していればHEADを保ち、pluginの配布物をこのOIDの内容から作る。"
            "公開中の配布物がこのOIDより新しければ作り直さない。pullは行わない。"
        ),
    )
    args = parser.parse_args([] if argv is None else argv)
    if args.published_head is not None and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", args.published_head):
        parser.error("--published-headには取得・検収済みの完全OIDを指定してください")
    if args.command != "job" and args.job_id is not None:
        parser.error(f"余分な引数です: {args.job_id}")
    return args


def _show_logs() -> int:
    records: list[tuple[str, str]] = []
    run_id = ""
    paths = update_log.generations(update_dotfiles_runtime.LOG_PATH, update_dotfiles_runtime.LOG_BACKUP_COUNT)
    for path in reversed(paths):
        try:
            with path.open(encoding="utf-8") as log_file:
                for line in log_file:
                    match = update_log.RECORD_HEADER.match(line)
                    if match is not None:
                        run_id = match[1]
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
    diff_output: str = ""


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
                        "直前のエラー出力で原因を確かめ、接続・認証・上流の未設定・rebaseの競合ならその原因を解消してください。"
                        f"未commitの変更が原因なら、{plugin}で git status --short を実行し、持ち主がcommit・pushした後"
                        "（自分の変更ならcommitした後）に update-dotfiles を再実行してください。",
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
        context.diff_output = diff_output
        update_dotfiles_runtime.logger.info("chezmoi diffの出力:\n%s", diff_output)
        if returncode != 0:
            update_dotfiles_runtime.continue_after_failure(
                stage.name,
                "差分の記録だけの段であり、chezmoi applyは続けます。chezmoi diffを単独で実行して原因を確かめてください。",
                update_dotfiles_runtime.last_stderr_tail,
            )
        return 0

    def chezmoi_apply(stage: update_dotfiles_stages.Stage) -> int:
        returncode, _ = _run_step(
            context.total,
            context.total,
            stage.name,
            ["chezmoi", "apply", "--force"],
            log_step_no=update_dotfiles_runtime.LOG_STAGE_TOTAL,
            timeout=stage.timeout_sec,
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

    # pyfltr: allow-comment 旧親は実行IDを渡さず、子の標準エラーを自分の永続ログに記録する。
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
    """更新処理を排他ロック下で直列実行し、最終exit codeを返す。"""
    args = _parse_args(argv)
    if args.command == "logs":
        return _show_logs()
    if args.command == "job":
        return update_dotfiles_job.main(["job", *([args.job_id] if args.job_id else [])])
    update_dotfiles_runtime.current_run_id = f"{time.time_ns()}-{os.getpid()}"
    update_dotfiles_runtime.published_head = args.published_head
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
            update_dotfiles_runtime.logger.info("update-dotfiles開始: root=%s", update_dotfiles_runtime.DOTFILES_ROOT)
            if log_handler is None:
                update_dotfiles_runtime.continue_after_failure(
                    "永続ログの開始",
                    f"{update_dotfiles_runtime.LOG_PATH.parent}の書込権限と空き容量を確認してください。",
                    "永続ログを開始できない",
                )
            try:
                git_timeout = update_dotfiles_process.git_timeout()
            except Exception as error:  # noqa: BLE001 -- 不明な設定読取失敗も安全に中断して結果を保存する。
                update_dotfiles_runtime.logger.error("git timeout設定が不正: %s", error)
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
            # Ctrl+Cの後にcmd.exeがバッチを打ち切ると、cmd側の再開まで届かないため、ここでも再開する。  pyfltr: allow-comment
            update_stopped_services.resume(process_tree.run_with_timeout)
            update_dotfiles_runtime.current_run_id = None
            update_dotfiles_runtime.published_head = None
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

"""POSIXのgit commitを有限実行し、中断時はhookの復元と所有子孫の回収を待つ。"""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import pathlib
import signal
import subprocess
import sys
import time
from collections.abc import Generator

import psutil
from agent_toolkit._common import commit_hook_environment, next_action, process_tree
from agent_toolkit._git import command as git_command
from pyfltr.command import execution_slot


@contextlib.contextmanager
def _finish_interruption() -> Generator[None]:
    previous = {number: signal.signal(number, signal.SIG_IGN) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _interrupt(process: subprocess.Popen[bytes]) -> None:
    with _finish_interruption(), process_tree.ProcessIdentityPins() as pins:
        try:
            root = psutil.Process(process.pid)
            pins.retain(root)
            targets = [root, *process_tree.collect_descendants(process.pid, pins=pins)]
        except psutil.NoSuchProcess:
            process.wait(timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
            return

        for target in targets:
            with contextlib.suppress(psutil.NoSuchProcess):
                target.send_signal(signal.SIGINT)
        alive = process_tree.wait_until_released(targets, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
        result = process_tree.stop_tree(None, known=alive, pins=pins)
        if residual := result.descriptions():
            raise process_tree.ReclaimError(residual, result.targets, context="git commit interruption")
        process.wait(timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)


def _term_as_interrupt(_number: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--timeout", required=True, type=float, help="実行枠の順番待ちを含むcommit全体の時間上限（正の有限秒数）"
    )
    parser.add_argument("commit_args", nargs=argparse.REMAINDER, help="--の後にgit commitの引数を指定する")
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeoutは正の有限秒数で指定する")
    if os.name != "posix":
        parser.error("この中断・退避復元の実行方法はPOSIX専用。Windowsでは確認済みのホスト実行手段を使う")
    arguments = args.commit_args[1:] if args.commit_args[:1] == ["--"] else args.commit_args
    deadline = time.monotonic() + args.timeout
    try:
        precheck = commit_hook_environment.message_precheck_command(sys.executable, arguments)
        if precheck:
            # 配布ランチャーが設定したsys.pathは子のpython -mに継承されない。  pyfltr: allow-comment
            root = pathlib.Path(__file__).resolve().parents[3]
            environment = dict(os.environ, PYTHONPATH=str(root), PYTHONSAFEPATH="1")
            status = process_tree.run_with_timeout(precheck, timeout=min(args.timeout, 15), env=environment).returncode
            if status:
                return status
    except process_tree.ReclaimError as error:
        residual = error.retry()
        diagnostic = (
            process_tree.residual_message(residual, context=error.context, retryable=False)
            if residual
            else "コミットメッセージの事前検査が中断し、再試行で子孫を回収した"
        )
        next_action.report(diagnostic, next_action="事前検査の原因と回収を確認し、同じcommit-with-timeoutを再実行する")
        return 125
    except subprocess.TimeoutExpired as error:
        next_action.report(
            str(error), next_action="メッセージを確認できる状態に戻し、同じcommit-with-timeoutを再実行してください。"
        )
        return 124
    except OSError as error:
        next_action.report(
            str(error), next_action="Gitの設定とメッセージの取得先を確認し、同じcommit-with-timeoutを再実行してください。"
        )
        return 1
    previous = signal.signal(signal.SIGTERM, _term_as_interrupt)

    try:
        with (
            execution_slot.hold(label="git commit", should_abort=lambda: time.monotonic() >= deadline),
            process_tree.process_scope(
                git_command.command_line(["commit", *arguments]),
                start_new_session=True,
            ) as process,
        ):
            try:
                code = process.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                _interrupt(process)
                return 124
            except KeyboardInterrupt:
                _interrupt(process)
                return 130
            return code if code >= 0 else 128 - code
    except KeyboardInterrupt:
        return 130
    except execution_slot.WaitAborted:
        if time.monotonic() < deadline:
            raise

        next_action.report(
            f"実行枠の順番待ちのまま時間上限（{args.timeout:.0f}秒）に達した。commitは開始していない",
            next_action="実行枠を保持している検証の終了を待つか、上限を延ばして同じcommitを再実行する",
        )
        return 124
    except (OSError, process_tree.ReclaimError) as error:
        next_action.report(
            str(error), next_action="表示された所有プロセスとhookの退避を確認し、回収・復元後に同じcommitを再実行する"
        )
        return 125
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())

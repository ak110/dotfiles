from __future__ import annotations

import argparse
import datetime
import pathlib
from collections.abc import Callable

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._plan import locations as _plan_locations

_HELP = """引き継ぎ記録の末尾へ、完了した工程と結果を記録時刻付きで1行追記する。

処理対象WI一覧は進捗ログを持たないため、`--handoff`で引き継ぎ記録のパスを渡す。
記録時刻は書込時点のシステム時計から`Z`付きのUTCで生成し、時刻を受け取る引数は持たない。
証拠から引用する過去の事象の時刻は、出所とともに`--result`へ書き、記録時刻と区別する。
"""

Clock = Callable[[], datetime.datetime]


class ProgressLogError(_next_action.ActionableError):
    """進捗ログを安全に更新できない場合のエラー。理由と次の操作を持つ。"""


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def append_handoff_log(
    handoff: pathlib.Path,
    completed_step: str,
    result: str,
    *,
    clock: Clock = _utc_now,
    writer: Callable[[pathlib.Path, str], None] = atomic_write,
) -> None:
    """引き継ぎ記録の末尾へ、記録時刻（UTC）付きの1行を追記する。

    記録先は値を書く時点で初めて作るため、未作成のファイルは新規に作る。
    """
    _plan_locations.reject_saved_plans_root_write(handoff)
    now = clock()
    if now.tzinfo is None:
        raise ProgressLogError(
            "引き継ぎ記録の時計にはタイムゾーンが必要です",
            next_action="`clock`へタイムゾーン付きの時刻を返す関数を渡す（CLIからの呼び出しでは発生しない）",
        )
    stamp = now.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    content = handoff.read_text(encoding="utf-8") if handoff.exists() else ""
    separator = "" if not content else "\n" if content.endswith("\n") else "\n\n"
    line = " ".join(f"{stamp} {completed_step}: {result}".splitlines())
    writer(handoff, content + separator + line + "\n")


def main(argv: list[str] | None = None, *, description: str | None = None) -> int:
    parser = argparse.ArgumentParser(description=description or _HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "plan_file",
        type=pathlib.Path,
        metavar="PATH",
        help="引き継ぎ記録のパス",
    )
    parser.add_argument("--completed-step", required=True, help="完了した工程")
    parser.add_argument("--result", required=True, help="結果・特記事項")
    parser.add_argument("--handoff", action="store_true", help="引き継ぎ記録へ追記する（必須）")
    args = parser.parse_args(argv)
    if not args.handoff:
        _next_action.report_failure(
            "処理対象WI一覧は進捗ログを持たない", next_action="`--handoff`を付け、引き継ぎ記録のパスを渡して再実行する"
        )
        return 2
    try:
        append_handoff_log(args.plan_file, args.completed_step, args.result)
    except _next_action.ActionableError as error:
        _next_action.report_failure(f"進捗ログを更新できません: {error.reason}", next_action=error.next_action)
        return 1
    except (OSError, ValueError) as error:
        _next_action.report_failure(
            f"進捗ログを更新できません: {error}",
            next_action="引き継ぎ記録のパスと読み書きの権限を確かめ、同じ引数で再実行する",
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

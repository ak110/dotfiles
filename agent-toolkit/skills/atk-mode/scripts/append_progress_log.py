from __future__ import annotations

import argparse
import datetime
import pathlib
import re
from collections.abc import Callable

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._plan import structure as _plan_format
from agent_toolkit._plan.structure.parsing import is_awi_plan

_HELP = """処理対象WI一覧の進捗ログへ工程と結果を追記する。

保存済みの一覧は、保存元の絶対パスを指定して取得してから更新する。
旧書式の計画では本文の進捗ログへ、`--handoff`では引き継ぎ記録の末尾へ追記する。
新書式の計画は進捗ログを持たない。

記録時刻は書込時点のシステム時計から生成し、時刻を受け取る引数は持たない。
旧書式の計画の進捗ログは時差付きの現地時刻、引き継ぎ記録は`Z`付きのUTCで書く。
証拠から引用する過去の事象の時刻は、出所とともに`--result`へ書き、記録時刻と区別する。
"""

Clock = Callable[[], datetime.datetime]


_CHECK_STRUCTURE = (
    "`atk run-script wi-processing-list-check -- <対象ファイルの絶対パス>`で計画の構造が基準を満たすか確かめ、"
    "指摘どおりに直してから再実行する"
)


class ProgressLogError(_next_action.ActionableError):
    """進捗ログを安全に更新できない場合のエラー。理由と次の操作を持つ。"""


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _local_now() -> datetime.datetime:
    return _utc_now().astimezone()


def _has_minute_rows(content: str) -> bool:
    rows = _plan_format.progress_log_rows(content)
    return any(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", stamp.strip()) for stamp, _, _ in rows)


def _escape_cell(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def _heading_names() -> frozenset[str]:
    """現行形式と読み取り互換形式の進捗ログ見出しを返す。"""
    return frozenset(
        {
            _plan_format.PLAN_H2_PROGRESS,
            _plan_format.PLAN_H2_CURRENT_PROGRESS,
            _plan_format.PLAN_H2_LEGACY_PROGRESS,
        }
    )


def _reject_awi_plan(content: str) -> None:
    if is_awi_plan(content):
        raise ProgressLogError("新書式の計画は進捗ログを持ちません。", next_action="進捗は会話や実行の原本を参照する")


def append_progress_log(
    plan_file: pathlib.Path | str,
    completed_step: str,
    result: str,
    *,
    clock: Clock = _local_now,
    writer: Callable[[pathlib.Path, str], None] = atomic_write,
) -> None:
    path = pathlib.Path(plan_file)
    _plan_locations.reject_saved_plans_root_write(path)
    original = path.read_bytes()
    try:
        content = original.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProgressLogError(
            "対象ファイルをUTF-8として読めません", next_action="対象ファイルをUTF-8で保存し直してから再実行する"
        ) from error

    _reject_awi_plan(content)
    lines = content.splitlines(keepends=True)
    headings = top_level_atx_headings(content, 2)
    matches = [index for index, (_, title) in enumerate(headings) if title in _heading_names()]
    if len(matches) != 1:
        raise ProgressLogError(f"進捗ログ見出しは1件必要です（実際={len(matches)}件）", next_action=_CHECK_STRUCTURE)

    try:
        _plan_format.progress_log_rows(content)
    except _next_action.ActionableError as error:
        raise ProgressLogError(error.reason, next_action=error.next_action) from error
    except ValueError as error:
        raise ProgressLogError(str(error), next_action=_CHECK_STRUCTURE) from error

    position = matches[0]
    token = headings[position][0]
    assert token.map is not None
    section_start = token.map[1]
    following = headings[position + 1][0] if position + 1 < len(headings) else None
    section_end = following.map[0] if following is not None and following.map is not None else len(lines)
    header_text = "| " + " | ".join(_plan_format.PLAN_PROGRESS_TABLE_HEADER) + " |"
    table_headers = [index for index in range(section_start, section_end) if lines[index].rstrip("\r\n").strip() == header_text]
    if len(table_headers) != 1:
        raise ProgressLogError(f"進捗ログの固定表は1件必要です（実際={len(table_headers)}件）", next_action=_CHECK_STRUCTURE)

    header_index = table_headers[0]
    if header_index + 1 >= section_end or not lines[header_index + 1].rstrip("\r\n").strip().startswith("|"):
        raise ProgressLogError("進捗ログの固定表に区切り行がありません", next_action=_CHECK_STRUCTURE)
    insertion = header_index + 2
    while insertion < section_end and lines[insertion].rstrip("\r\n").strip().startswith("|"):
        insertion += 1

    now = clock()
    if now.tzinfo is None:
        raise ProgressLogError(
            "進捗ログの時計にはタイムゾーンが必要です",
            next_action="`clock`へタイムゾーン付きの時刻を返す関数を渡す（CLIからの呼び出しでは発生しない）",
        )
    stamp = now.strftime("%Y-%m-%d %H:%M") if _has_minute_rows(content) else now.isoformat(timespec="seconds")
    row = f"| {stamp} | {_escape_cell(completed_step)} | {_escape_cell(result)} |"
    newline = "\r\n" if "\r\n" in content else "\n"
    if insertion == len(lines):
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
            row_line = row
        else:
            row_line = row + newline
    else:
        row_line = row + newline
    lines.insert(insertion, row_line)
    writer(path, "".join(lines))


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
        help="処理対象WI一覧のパス。--handoffでは引き継ぎ記録",
    )
    parser.add_argument("--completed-step", required=True, help="完了した工程")
    parser.add_argument("--result", required=True, help="結果・特記事項")
    parser.add_argument("--handoff", action="store_true", help="計画の代わりに引き継ぎ記録のパスを使う")
    args = parser.parse_args(argv)
    try:
        if args.handoff:
            append_handoff_log(args.plan_file, args.completed_step, args.result)
        else:
            append_progress_log(args.plan_file, args.completed_step, args.result)
    except _next_action.ActionableError as error:
        _next_action.report_failure(f"進捗ログを更新できません: {error.reason}", next_action=error.next_action)
        return 1
    except (OSError, ValueError) as error:
        _next_action.report_failure(
            f"進捗ログを更新できません: {error}",
            next_action="計画または引き継ぎ記録のパスと読み書きの権限を確かめ、同じ引数で再実行する",
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

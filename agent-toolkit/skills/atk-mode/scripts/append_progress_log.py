"""計画ファイルの進捗ログへ実行時刻を含む1行を追記する。  pyfltr: allow-comment

保存済み計画の領域（private-notesの`plans`配下）の計画は変更せずに失敗する。
保存済みの一覧と付属記録を更新する場合は、保存元を絶対パスで指定して取得する。取得先の絶対パスで元の保存先へ保存する。
`--commit`と`--rewrite-map`の対応は、計画（`--handoff`では引き継ぎ記録）と同じディレクトリで同じstemの
`<stem>.wi-commits.jsonl`へ短縮OIDで記録する。
旧書式の計画と引き継ぎ記録には、同時に進捗の行を本文へ追記する。
新書式の計画（frontmatterを持つ計画）は進捗ログを持たないため、本文を変えずに対応だけを記録する。

進捗だけの追記は旧書式の計画Markdownと`--completed-step`・`--result`を渡す。
commit対応の記録は、`--commit`・`--previous-head`・`--awi`・絶対パスの`--worktree`を渡す。
旧書式の計画と`--handoff`では`--completed-step`・`--result`も必須とし、新書式の計画では渡しても本文へ書かない。
`--handoff`は引き継ぎ記録への追記に使う。commit対応の記録・履歴更新では対象集合を`--allowed-awi`で渡す。
対応の取得は`plan-commits`が行う。
記録済みcommitへAWIを追加するには、旧OIDを同じOIDへ写す分割指定
（`{"<旧OID>": [{"commit": "<同じOID>", "awi": [<記録後の全AWI>]}]}`）を`--rewrite-map`へ渡す。
計画の関連WI（`--handoff`では`--allowed-awi`）に無いAWIは記録を変えずに拒否する。
引き継ぎ記録へ記録時刻付きの進捗を残す場合は、引き継ぎ記録と`--handoff`、`--completed-step`、`--result`だけを渡す。

記録時刻は書込時点のシステム時計から生成し、時刻を受け取る引数は持たない。
計画の進捗ログは時差付きの現地時刻、引き継ぎ記録は`Z`付きのUTCで書く。
証拠から引用する過去の事象の時刻は、出所とともに`--result`へ書き、記録時刻と区別する。
"""

from __future__ import annotations

import argparse
import datetime
import glob
import json
import pathlib
import re
from collections.abc import Callable

from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._plan import commit_mapping
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._plan import structure as _plan_format
from agent_toolkit._plan.structure.parsing import is_awi_plan

Clock = Callable[[], datetime.datetime]


_CHECK_STRUCTURE = (
    "`atk run-script wi-processing-list-check -- <計画ファイルの絶対パス>`で計画の構造が基準を満たすか確かめ、"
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
        raise ProgressLogError("新書式の計画は進捗ログを持ちません。", next_action="進捗は引き継ぎ記録へ書く")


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
            "計画ファイルをUTF-8として読めません", next_action="計画ファイルをUTF-8で保存し直してから再実行する"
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


def _record_mapping(args: argparse.Namespace, parser: argparse.ArgumentParser) -> bool:
    if not (args.commit or args.previous_head or args.rewrite_map or args.get_commits or args.awi or args.allowed_awi):
        return False
    if args.commit and args.previous_head is None:
        parser.error("--commitには作成前のHEADを--previous-headで渡す必要があります")
    if args.previous_head is not None and not args.commit:
        parser.error("--previous-headは--commitと組で指定します")
    if args.worktree is None or not args.worktree.is_absolute():
        parser.error("commit対応には絶対パスの--worktreeが必要です")
    read_path = args.plan_file
    if args.get_commits and not args.handoff and not read_path.is_file():
        notes = _plan_locations.private_notes_root()
        directory, relative, saved = _plan_locations.locate_plan_input(read_path, private_notes=notes)
        if directory is None or saved or relative.parent != pathlib.Path():
            raise ProgressLogError(
                f"計画ファイルが存在しません: {read_path}",
                next_action="実在する計画ファイルの絶対パスを指定する",
            )
        saved_root = _plan_locations.saved_plans_root(notes, directory).resolve()
        candidates = sorted(
            path
            for path in saved_root.rglob(glob.escape(relative.name))
            if path.relative_to(path.parent) == relative
            and path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(saved_root)
        )
        if len(candidates) != 1:
            raise ProgressLogError(
                f"保存済み計画を一意に特定できません（同名={len(candidates)}件）: {read_path.name}",
                next_action="実在する保存済み計画ファイルの絶対パスを指定する",
            )
        read_path = candidates[0]
    content = read_path.read_text(encoding="utf-8")
    progress = _records_progress(args, content)
    if args.handoff:
        allowed = commit_mapping.validate_wis(args.allowed_awi or [])
    else:
        allowed = commit_mapping.plan_allowed_wis(content, read_path)
    targets = args.awi if args.awi is not None else sorted(allowed) if args.get_commits else []
    if args.get_commits or args.commit:
        commit_mapping.validate_targets(targets, allowed)
    events = commit_mapping.read_events(read_path, content)
    if args.get_commits:
        try:
            result = commit_mapping.get_commits(args.worktree, events, targets, allowed)
        except commit_mapping.CommitMappingError as error:
            if args.awi is None and isinstance(error, commit_mapping.CommitGitError):
                raise ProgressLogError(
                    error.reason + "。解決できないcommitは別のリポジトリのものである可能性があります",
                    next_action="`atk run-script wi-processing-list-commits -- <Markdownの絶対パス> "
                    "--worktree <対象worktreeの絶対パス> "
                    "--awi <対象AWI>`で再実行する。引き継ぎ記録には--handoffと対象全件の--allowed-awiも指定する。"
                    + error.next_action,
                ) from error
            if args.awi is not None or not error.reason.startswith("実装commitの記録がありません:"):
                raise
            raise ProgressLogError(
                error.reason,
                next_action="実装差分なしで終了するAWIを除いた対象を--awiで指定して再実行する。"
                "実装commitを持つ項目は生成側が`atk run-script wi-processing-list-progress --`で対応記録を補って再取得する",
            ) from error
        for wi, commits in result.items():
            print(json.dumps({"awi": wi, "commits": commits}, ensure_ascii=False))
        return True
    if args.commit:
        assert isinstance(args.previous_head, str)
        event = commit_mapping.commit_event(
            args.worktree, args.commit, args.previous_head, args.awi or [], allowed, events=events
        )
    elif args.rewrite_map:
        mapping = commit_mapping.read_mapping(args.worktree, events, allowed)
        event = commit_mapping.rewrite_event(args.worktree, args.rewrite_map, mapping, allowed)
    else:
        parser.error(
            "--awi、--allowed-awi、--previous-headには--commitか--rewrite-mapが必要です。"
            "対応の取得は`atk run-script wi-processing-list-commits`で行う"
        )
        return False
    # 本文を書かない対応の記録にも、保存済み計画の保護を適用する。  # pyfltr: allow-comment
    _plan_locations.reject_saved_plans_root_write(args.plan_file)
    # 進捗の行を先に追記し、構造の不正で失敗した場合は対応記録ファイルも変えない。
    if args.handoff:
        append_handoff_log(args.plan_file, args.completed_step, args.result)
    elif progress:
        append_progress_log(args.plan_file, args.completed_step, args.result)
    commit_mapping.append_event(args.plan_file, event)
    return True


def _records_progress(args: argparse.Namespace, content: str | None = None) -> bool:
    if args.get_commits:
        return False
    if args.handoff or not (args.commit or args.rewrite_map):
        return True
    if content is None:
        try:
            return not is_awi_plan(pathlib.Path(args.plan_file).read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError:
            # 読み込みの失敗は記録の処理で報告する。  # pyfltr: allow-comment
            return True
    return not is_awi_plan(content)


def _validate_required_inputs(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    required: list[str] = []
    progress = _records_progress(args)
    if progress:
        required.extend(("completed_step", "result"))
    mapping = bool(args.get_commits or args.commit or args.rewrite_map)
    if mapping:
        required.append("worktree")
    if args.commit:
        required.extend(("previous_head", "awi"))
    if args.handoff and mapping:
        required.append("allowed_awi")
    missing = ["--" + name.replace("_", "-") for name in required if not getattr(args, name)]
    if args.worktree is not None and not args.worktree.is_absolute():
        missing.append("--worktree（絶対パスが必要）")
    if missing:
        command = "plan-commits" if args.get_commits else "plan-progress"
        example = f"atk run-script {command} -- <Markdownの絶対パス> --worktree <対象worktreeの絶対パス>"
        if progress:
            example += " --completed-step <工程> --result <結果>"
        if args.commit:
            example += " --commit <新HEAD> --previous-head <作成前HEAD> --awi <対応AWI>"
        elif args.rewrite_map:
            example += " --rewrite-map <対応表の絶対パス>"
        if args.handoff and mapping:
            example += " --handoff --allowed-awi <記録の対象AWI>（全件を反復）"
        elif args.handoff:
            example = (
                "atk run-script wi-processing-list-progress -- <引き継ぎ記録の絶対パス> "
                "--handoff --completed-step <工程> --result <結果>"
            )
        parser.error("不足または不正な必須入力: " + ", ".join(missing) + "\n次の操作: " + example + " で再実行する")


def main(argv: list[str] | None = None, *, description: str | None = None, retrieval: bool = False) -> int:
    parser = argparse.ArgumentParser(
        description=description or __doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="%(prog)s PATH --worktree DIR [--awi WI ...] [--handoff --allowed-awi WI ...]" if retrieval else None,
    )
    parser.add_argument(
        "plan_file",
        type=pathlib.Path,
        metavar="PATH",
        help="入力の計画Markdownのパス。--handoffでは引き継ぎ記録Markdown。"
        "commit対応は同じstemのJSONLから読み、JSONL自体をこの位置引数には渡さない",
    )
    if retrieval:
        parser.set_defaults(
            completed_step=None, result=None, commit=None, previous_head=None, rewrite_map=None, get_commits=True
        )
    else:
        _add_record_arguments(parser)
        parser.set_defaults(get_commits=False)
    parser.add_argument(
        "--awi",
        action="append",
        help="対応するAWIファイル名。--commitでは必須。取得では省略時に許可集合の全件を対象とする。複数対象は反復指定",
    )
    parser.add_argument(
        "--worktree",
        type=pathlib.Path,
        metavar="DIR",
        help="commit対応の記録・履歴更新・取得で必須となる対象worktreeの絶対パス",
    )
    parser.add_argument(
        "--handoff",
        action="store_true",
        help="引き継ぎ記録へ記録時刻（UTC）付きの進捗を追記する。"
        "--commit、--rewrite-mapまたは取得の操作と組で使う時は、commit対応を記録・履歴更新・取得する",
    )
    parser.add_argument(
        "--allowed-awi", action="append", help="引き継ぎ記録の対象AWI全件。--handoffのcommit対応では反復指定が必須"
    )
    args = parser.parse_args(argv)
    _validate_required_inputs(args, parser)
    failure_title = "commit対応を取得できません" if args.get_commits else "進捗ログを更新できません"
    try:
        if _record_mapping(args, parser):
            return 0
        if args.handoff:
            append_handoff_log(args.plan_file, args.completed_step, args.result)
        else:
            append_progress_log(args.plan_file, args.completed_step, args.result)
    except _next_action.ActionableError as error:
        action = error.next_action
        if isinstance(error, commit_mapping.CommitGitError):
            action += "。--worktreeが対象作業ツリーを指すか確かめ、同じ引数で再実行する"
        _next_action.report(f"{failure_title}: {error.reason}", next_action=action)
        return 1
    except (OSError, ValueError) as error:
        _next_action.report(
            f"{failure_title}: {error}",
            next_action="計画または引き継ぎ記録のパスと読取権限を確かめ、同じ引数で再実行する"
            if args.get_commits
            else "計画または引き継ぎ記録のパスと読み書きの権限を確かめ、同じ引数で再実行する",
        )
        return 1
    return 0


def _add_record_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--completed-step",
        help="完了した工程。旧書式の計画と--handoffでは必須。新書式の計画のcommit対応では本文へ書かない",
    )
    parser.add_argument(
        "--result", help="結果・特記事項。旧書式の計画と--handoffでは必須。新書式の計画のcommit対応では本文へ書かない"
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--commit",
        help="対応を記録する区間の末尾commit。現在のHEADか、そのfirst-parentの履歴上のcommitを指定し、"
        "--previous-headから末尾までのfirst-parentのcommitを同じAWI集合へ対応付ける。"
        "mergeは競合解消か追加編集を含む場合だけ記録し、取り込んだ他レーンのcommitは対応付けない。"
        "取り込み後もAWI集合ごとの区間を区間ごとに記録できる。記録済みcommitを含む範囲と、変更のない接続mergeだけの範囲は受け付けない",
    )
    parser.add_argument(
        "--previous-head",
        help="記録する区間の直前のcommit。操作の直前に取得したHEADも使える。短縮OIDか完全OID。--commitでは必須",
    )
    operation.add_argument(
        "--rewrite-map",
        type=pathlib.Path,
        metavar="PATH",
        help="検収済みの旧OIDから新OIDへの対応を保存したJSONファイルの絶対パス。OIDは短縮OIDか完全OID。"
        '分割は旧OIDの値に[{"commit":"新OID","awi":["WIファイル名"]}]を指定し、全旧AWIを割り当てる',
    )


if __name__ == "__main__":
    raise SystemExit(main())

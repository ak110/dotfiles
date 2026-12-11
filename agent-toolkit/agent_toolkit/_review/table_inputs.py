"""レビュー表の読み取りと修正着手・再レビューの受理条件。 pyfltr: allow-comment"""

from __future__ import annotations

from pathlib import Path

from agent_toolkit._common.next_action import ActionableError as _ActionableError
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._review.review_table_format import (
    _OWN_RECORD_PREFIX,
    _normalized,
    _parse_text,
    _row_position,
    _valid_verdicts,
    _validate_rows,
    decision_content,
    require_decision,
    undecided_next_action,
    undecided_response_rows,
)

CI_REVIEW_TABLE_NAME_FORMAT = "ci-<修正系列の開始時のHEADの7文字以上の一意な短縮OID>.exec-review.tsv"
_INPUT_GUIDANCE = (
    "記録済みのレビュー指摘管理表の絶対パス（`.exec-review.tsv`）を確認する。旧名の表も改名せず、そのパスを指定する。"
    f"CI対応の表を探す場合は`{CI_REVIEW_TABLE_NAME_FORMAT}`を確認する。"
    "標準入力、パイプおよびプロセス置換は受理しない"
)


def _path(raw_path: str) -> Path:
    return Path(raw_path).expanduser().resolve()


def find_ci_review_table(series_head: str, *, home: Path) -> Path | None:
    name = f"ci-{series_head}.exec-review.tsv"
    tables = []
    for directory in _plan_locations.PLAN_DIRECTORIES:
        table = _plan_locations.working_lists_root(home, directory) / name
        try:
            table.lstat()
        except FileNotFoundError:
            continue
        tables.append(table)
    if len(tables) > 1:
        raise _ActionableError(
            f"同名の作業中のCI対応レビュー指摘管理表があります: {', '.join(map(str, tables))}",
            next_action="修正系列で使っていた表を確かめ、別の表を作業先の外へ退避してから再レビューを送り直す",
        )
    return tables[0] if tables else None


def _read_table_text(path: Path) -> str:
    """レビュー指摘管理表の本文をUTF-8で読む。

    通常ファイル以外は読み込みを試みずに拒否する。標準入力とプロセス置換は`/dev/fd`配下の
    パイプとして渡り、読み込むと書き込み側を待って停止するためである。
    存在しない場合と通常ファイルでない場合を別の文面にするのは、パイプを`/dev/stdin`として
    渡すと`_path`の解決が存在しないパスへ至り、同じ文面では原因を判別できないためである。
    """
    if not path.exists():
        raise _ActionableError(f"レビュー指摘管理表を読み込めない: {path}: 存在しない", next_action=_INPUT_GUIDANCE)
    if not path.is_file():
        raise _ActionableError(f"レビュー指摘管理表を読み込めない: {path}: 通常ファイルではない", next_action=_INPUT_GUIDANCE)
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise _ActionableError(f"レビュー指摘管理表を読み込めない: {path}: {error}", next_action=_INPUT_GUIDANCE) from error


def _read(path: Path) -> list[list[str]]:
    return [row for _, row in _parse_text(_read_table_text(path))]


def _is_repair_finding(row: list[str]) -> bool:
    return row[1] == "exec-review" and not row[2].strip().startswith(_OWN_RECORD_PREFIX)


def require_repair_decisions(path: str | Path) -> None:
    """修正着手の前に、実行レビューの指摘の採否を検査する。  pyfltr: allow-comment

    未応答の指摘は、roundによらず採否の記録を求める。応答があり採否がない指摘も拒否する。
    採否の要否を表の現在のroundで決めると、別の行の再確認でroundが進んだときに、採否のない指摘を見逃すため。
    """
    target = _path(str(path))
    rows = _read(target)
    _validate_rows(rows)
    undecided = undecided_response_rows(rows)
    if undecided:
        raise _ActionableError(
            f"修正前の採否を確認できない: {target}・応答があり採否が無い: {'、'.join(map(_row_position, undecided))}",
            next_action=undecided_next_action(undecided),
        )
    for row_id, row in enumerate(rows, start=1):
        if not _is_repair_finding(row) or row[5].strip() or row[6].strip():
            continue
        try:
            require_decision(rows, row_id, decision_content(row))
        except _ActionableError as error:
            raise _ActionableError(
                f"修正前の採否を確認できない: {target}・ラウンド{_normalized(row[0])}・{error.reason}",
                next_action=f"{error.next_action}。採否を決める担当へ結果だけを渡す場合は、定型を使わず自由文のsend_messageで管理表と指摘原本を連絡する。修正着手は担当が採否を補ってから再実行する",
            ) from error


def _current_round(rows: list[list[str]], track: str) -> int:
    rounds = [0]
    for row_id, row in enumerate(rows, start=1):
        if row[1] == track:
            rounds.append(int(_normalized(row[0])))
            rounds.extend(entry[0] for entry in _valid_verdicts(rows, row_id))
    return max(rounds)


def _response_column(row: list[str]) -> int | None:
    return 5 if row[5].strip() else 6 if row[6].strip() else None


def _latest_recheck_candidates(rows: list[list[str]], round_value: int, track: str) -> tuple[int, list[int]] | None:
    candidates = [
        (row_id, row)
        for row_id, row in enumerate(rows, start=1)
        if row[1] == track and int(_normalized(row[0])) < round_value and not row[2].strip().startswith(_OWN_RECORD_PREFIX)
    ]
    if not candidates:
        return None
    latest = max(int(_normalized(row[0])) for _, row in candidates)
    return latest, [row_id for row_id, row in candidates if int(_normalized(row[0])) == latest]


def require_recheck_responses(path: Path, round_value: int | None) -> None:
    rows = _read(path)
    _validate_rows(rows, require_responses=False)
    next_round = _current_round(rows, "exec-review") + 1 if round_value is None else round_value
    selection = _latest_recheck_candidates(rows, next_round, "exec-review")
    if selection is None:
        return
    latest, row_ids = selection
    missing = [_row_position(row_id) for row_id in row_ids if _response_column(rows[row_id - 1]) is None]
    if missing:
        if round_value is None:
            raise _ActionableError(
                f"再レビューは未配送: {path} のラウンド{latest}に未応答の指摘が{len(missing)}件ある: {'、'.join(missing)}",
                next_action=(
                    "判断待ちの行は判断権限のある担当へ上げ、全行に応答を記録してから"
                    f"`instruction: 再レビューせよ`と`round: {next_round}`で送り直す。"
                    "質問への回答など再レビューの依頼でない本文は、1行目を`再レビューの依頼ではない`にする"
                ),
            )
        raise _ActionableError(
            f"再レビューは未配送: {path} のラウンド{latest}に未応答の指摘がある: {'、'.join(missing)}",
            next_action="`atk review-table respond`で対象行へ応答を記録してから、同じ再レビューを送り直す",
        )

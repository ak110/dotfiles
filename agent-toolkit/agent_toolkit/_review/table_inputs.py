from __future__ import annotations

import re
from pathlib import Path

from agent_toolkit._common import delivery_class as _delivery_class
from agent_toolkit._common.next_action import ActionableError as _ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import locations as _plan_locations
from agent_toolkit._review.review_table_format import (
    _OWN_RECORD_PREFIX,
    _normalized,
    _parse_text,
    _row_position,
    _valid_verdicts,
    _validate_rows,
)

WI_REVIEW_TABLE_NAME_FORMAT = "wi-<処理開始時点のOID>-<先頭WIのstem>.exec-review.tsv"
WI_REVIEW_TABLE_NAME = re.compile(r"wi-([0-9a-f]{7,64})-([0-9]{8}-[0-9]{6}-[0-9]{3})\.exec-review\.tsv")
CI_REVIEW_TABLE_NAME_FORMAT = "ci-<修正系列の開始時のHEADの7文字以上の一意な短縮OID>.exec-review.tsv"
_INPUT_GUIDANCE = (
    "`atk review-table list`で作業先の表を確認し、目的の表の絶対パス（`.exec-review.tsv`）を指定し直す。"
    "`atk review-table list <先頭WIのファイル名>`で絞り込める。旧名の表も改名せず、そのパスを指定する。"
    f"CI対応の表を探す場合は`{CI_REVIEW_TABLE_NAME_FORMAT}`を確認する。"
    "標準入力、パイプおよびプロセス置換は受理しない"
)


def is_wi_review_name(name: str) -> bool:
    return WI_REVIEW_TABLE_NAME.fullmatch(name) is not None


def new_wi_review_path(oid: str, wi: str) -> Path:
    stem = wi.removesuffix(".md")
    name = f"wi-{oid}-{stem}.exec-review.tsv"
    parsed = WI_REVIEW_TABLE_NAME.fullmatch(name)
    if not parsed or parsed[1] != oid or len(oid) not in (40, 64):
        raise _ActionableError(
            Check.MISTAKE.explain(f"--new-wiの開始時のHEADか先頭WIの名前が不正: {oid} {wi}"),
            next_action="--new-wi <開始時のHEADの完全OID> <先頭WIのファイル名> を指定してください",
        )
    target = _plan_locations.working_plans_root() / name
    pattern = f"wi-{oid[:7]}*-{stem}.exec-review.tsv"
    notes = _plan_locations.private_notes_root()
    for directory in _plan_locations.PLAN_DIRECTORIES:
        working = _plan_locations.working_lists_root(None, directory)
        saved = _plan_locations.saved_plans_root(notes, directory)
        for path in (*working.glob(pattern), *saved.glob(f"[0-9]*/[0-9]*/{pattern}")):
            match = WI_REVIEW_TABLE_NAME.fullmatch(path.name)
            if path == target or not match or not path.is_file():
                continue
            if not (oid.startswith(match[1]) or match[1].startswith(oid)):
                continue
            raise _ActionableError(
                Check.DATA.explain(f"同じWIに開始時のOIDの先頭が一致する表が既に存在する: {path}"),
                next_action=(
                    "既存の表の絶対パスを指定してください"
                    if path.parent == working
                    else f"`atk review-records checkout {path}`で取り直し、取得した表の絶対パスを指定してください"
                ),
            )
    return target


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
    """通常ファイル以外は読み込みを試みずに拒否する。
    標準入力とプロセス置換は`/dev/fd`配下のパイプとして渡り、読み込むと書き込み側を待って停止するためである。
    pyfltr: allow-comment(外部制約)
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
    target = _path(str(path))
    rows = _read(target)
    _validate_rows(rows)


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
            raise _delivery_class.mark(
                _ActionableError(
                    f"再レビューは未配送: {path} のラウンド{latest}に未応答の指摘が{len(missing)}件ある: {'、'.join(missing)}",
                    next_action=(
                        "判断待ちの行は判断権限のある担当へ上げ、全行に応答を記録してから"
                        f"`instruction: 再レビューせよ`と`round: {next_round}`で送り直す。"
                        "質問への回答など再レビューの依頼でない本文は、1行目を`再レビューの依頼ではない`にする"
                    ),
                ),
                _delivery_class.RESENDABLE,
            )
        raise _delivery_class.mark(
            _ActionableError(
                f"再レビューは未配送: {path} のラウンド{latest}に未応答の指摘がある: {'、'.join(missing)}",
                next_action="`atk review-table respond`で対象行へ応答を記録してから、同じ再レビューを送り直す",
            ),
            _delivery_class.RESENDABLE,
        )

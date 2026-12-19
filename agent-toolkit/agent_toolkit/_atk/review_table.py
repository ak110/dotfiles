"""レビュー指摘管理表の7列TSVを排他更新する。 pyfltr: allow-comment

列とラベルの書式は`review_table_format`、`atk review-table`の引数の解析は`review_table_cli`が扱う。

排他ロックはロックファイルのディレクトリ（`agent_toolkit._common.state_paths.lock_dir`）へ置く。
表と同じディレクトリにロックファイルを生成すると、処理対象WI一覧と付属記録の回収後も
ロックだけが作業先に残り、一覧と親ディレクトリの回収を妨げる。
表の本体ファイル自身へのロックには移行できない。更新は一時ファイルの原子的置換で行い、
置換のたびにinodeが変わるため、本体を開いて取得したロックは後続の更新と同じ実体を指さない。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shlex
import sys
from collections.abc import Callable, Generator
from pathlib import Path
from typing import NotRequired, TypedDict

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import body_match as _body_match
from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.rejection import Check
from agent_toolkit._review import similar_review as _similar_review
from agent_toolkit._review.review_table_format import (
    _KEY_COLUMN_COUNT,
    _OWN_RECORD_PREFIX,
    _ROUND_RE,
    _TRACK_READ_VALUES,
    _TRANSFER_TARGET_RE,
    ACCEPTANCE_RESULT_LABEL,
    COLUMNS,
    DECISION_MAKER_VALUES,
    NO_RESPONSE_REASON_LABELS,
    RECHECK_DONE,
    RECHECK_LABEL,
    RECHECK_VERDICTS,
    REREGISTERED_CLASSIFICATION,
    SIMILAR_REVIEW_LABEL,
    TRACK_VALUES,
    _cell,
    _is_carried_row,
    _key,
    _label_values,
    _normalize_track,
    _normalized,
    _parse_text,
    _require_labels,
    _row_position,
    _valid_verdicts,
    _validate_rows,
    bind_recheck,
    carried_issue,
    decision_content,
    display_row,
    issue_content,
    issue_digest,
    issue_with_decision,
    mark_issue,
    reject_recheck_label,
    require_carried_issue,
    require_decision,
    requires_acceptance_result,
    response_content,
    response_disposition,
    response_labels,
    response_with_history,
    uses_versioned_response,
    withdrawn_reason,
)
from agent_toolkit._review.table_inputs import (
    _current_round,
    _is_repair_finding,
    _latest_recheck_candidates,
    _path,
    _read,
    _read_table_text,
    _response_column,
)

_SAVED_ADD_MISMATCH_NEXT_ACTION = (
    "保存は済んでいる。`atk review-table show <PATH>`で追加した行のlocation列とissue列を確認し、"
    "送信元本文と異なる場合は表ファイルの該当行を送信元本文へ直す"
)
_SAVED_RESPONSE_MISMATCH_NEXT_ACTION = (
    "保存は済んでいる。`atk review-table show <PATH>`で保存結果を確認し、"
    "`atk review-table respond <PATH> --row-id <ROW_ID>`で直す"
)
_SAVED_UNRESOLVED_NEXT_ACTION = recover_from_failure(
    component="レビュー表の保存",
    evidence="診断と表の保存原本",
    first_step="`atk review-table show <PATH>`で保存結果を確認する",
    retry="既存の保存結果を確認してから未反映の処理だけを再実行する",
)
_ActionableError = _next_action.ActionableError


class _PreviousFindings(TypedDict):
    round: int
    row_ids: list[int]


class _RoundNumbers(TypedDict):
    current_round: int
    next_round: int


class _Summary(_RoundNumbers):
    round: int
    track: str
    total_count: int
    unanswered_count: int
    answered_count: int
    previous_findings: NotRequired[list[_PreviousFindings]]
    history_command: NotRequired[str]
    repetition_guidance: NotRequired[str]
    recheck_round: NotRequired[int]
    recheck_pending_row_ids: NotRequired[list[int]]
    recheck_pending_count: NotRequired[int]
    recheck_counts: NotRequired[dict[str, int]]


def read_rows(path: str | Path) -> list[list[str]]:
    return _read(Path(path))


def validate(path: str | Path, *, require_responses: bool = True) -> int:
    target = _path(str(path))
    rows = _read(target)
    _validate_rows(rows, require_responses=require_responses, require_decisions=require_responses)
    label = "応答欄を含めて検証した" if require_responses else "構造を検証した"
    _outcome.report_success(f"{label}: {target}（{len(rows)}件）")
    return 0


def _require_repair_finding(row: list[str], row_id: int) -> None:
    if not _is_repair_finding(row):
        raise _ActionableError(
            Check.MISTAKE.explain(f"{_row_position(row_id)}は実行レビューの指摘ではない"),
            next_action="showで実行レビューの指摘行を確認し、--row-idで指定する",
        )


def _write_atomic(path: Path, rows: list[list[str]]) -> None:
    content = "".join("\t".join(_cell(value) for value in row) + "\n" for row in rows)
    atomic_write(path, content, fsync=True)


def lock_path(path: str | Path) -> Path:
    """レビュー指摘管理表の排他に使うロックファイルのパスを返す。

    格納先を表と同じディレクトリから分離し、対象の絶対パスのダイジェストで名前を一意にする。
    分離の理由と本体ファイル自身をロックできない理由はモジュールのdocstringが述べる。
    ロックファイルは解放後も削除しない。削除してから再取得するまでの間に別の主体が同名のファイルを
    生成した場合、別々の実体へロックを取得した2主体が同時に表を更新する。
    """
    target = Path(path).expanduser().resolve(strict=False)
    digest = hashlib.sha256(target.as_posix().encode("utf-8")).hexdigest()[:32]
    return _state_paths.lock_dir() / "review-table" / f"{digest}.lock"


@contextlib.contextmanager
def _table_lock(path: Path) -> Generator[None]:
    """レビュー指摘管理表の排他ロックを取得し、離脱時に解放する。"""
    target_lock = lock_path(path)
    target_lock.parent.mkdir(parents=True, exist_ok=True)
    with target_lock.open("a+", encoding="utf-8") as lock_file:
        _file_lock.acquire_lock(lock_file)
        try:
            yield
        finally:
            _file_lock.release_lock(lock_file)


def _locked_update(
    path: Path,
    updater: Callable[[list[list[str]]], list[list[str]]],
    *,
    verify: Callable[[list[list[str]], list[list[str]]], None] | None = None,
) -> list[list[str]]:
    """ロック内で再読込・検証・更新・原子的置換を実行する。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _table_lock(path):
        rows = _read(path) if path.exists() else []
        _validate_rows(rows)
        updated = updater(rows)
        if path.exists() and updated == rows:
            return updated
        _validate_rows(updated)
        _write_atomic(path, updated)
        if verify is not None:
            verify(updated, _read(path))
        return updated


def init(path: str | Path) -> int:
    target = _path(str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    with _table_lock(target):
        if target.exists():
            raise _ActionableError(
                Check.DATA.explain(f"レビュー指摘管理表が既に存在する: {target}"), next_action="既存の表をそのまま使う"
            )
        _write_atomic(target, [])
    _outcome.report_success(f"レビュー指摘管理表を作成した: {target}", _outcome.ResultKind.VALUE_OUTPUT)
    print(target)
    return 0


def add(path: str | Path, round_value: str, track: str, location: str, issue: str, level: str = "") -> int:
    row = [round_value, _normalize_track(track), location, issue, level, "", ""]
    return _add_rows(_path(str(path)), [row])


def _require_current_round(rows: list[list[str]], track: str, round_number: int) -> None:
    current = _current_round(rows, track)
    if round_number < current:
        raise _ActionableError(
            Check.MISTAKE.explain(f"同じtrackの現在のroundは{current}で、ラウンド{round_number}へは記録できない"),
            next_action=(
                f"--roundへ現在のレビューのラウンド番号（{current}以上）を指定する。"
                "現在のroundは指摘の行と有効な判定の最大のroundで、前のroundの記録は変えない"
            ),
        )


def _add_rows(target: Path, additions: list[list[str]]) -> int:
    """全入力を検証して1回追記し、ロック内で保存した全行を読み戻す。"""
    _validate_rows(additions)

    def updater(rows: list[list[str]]) -> list[list[str]]:
        for row in additions:
            _require_current_round(rows, row[1], int(_normalized(row[0])))
        if {_key(row) for row in additions} & {_key(existing) for existing in rows}:
            raise _ActionableError(
                Check.MISTAKE.explain("先頭4列の複合キーが重複している"),
                next_action="同じ指摘なら追加は不要。別の指摘ならlocationかissueを区別して追加し直す",
            )
        return [*rows, *additions]

    def verify(expected_rows: list[list[str]], saved_rows: list[list[str]]) -> None:
        by_key: dict[tuple[str, str, str, str], list[list[str]]] = {}
        for saved in saved_rows:
            by_key.setdefault(_key(saved), []).append(saved)
        for row in additions:
            matches = by_key.get(_key(row), [])
            if len(matches) != 1:
                raise _ActionableError(
                    Check.DATA.explain(f"追加した行を保存済みの表から一意に解決できない: {len(matches)}件"),
                    next_action=_SAVED_UNRESOLVED_NEXT_ACTION,
                )
            for column in ("location", "issue"):
                index = COLUMNS.index(column)
                expected, saved = (
                    (issue_content(row), issue_content(matches[0])) if column == "issue" else (row[index], matches[0][index])
                )
                if _body_match.verdict(expected, saved) == "一致":
                    continue
                position = _body_match.first_difference(expected, saved)
                raise _ActionableError(
                    Check.DATA.explain(
                        f"保存本文が送信元本文と一致しない: {target}\n"
                        f"不一致の列: {column}\n"
                        f"最初の差異: {position}文字目\n"
                        f"送信元本文:\n{expected}\n"
                        f"保存本文:\n{saved}"
                    ),
                    next_action=_SAVED_ADD_MISMATCH_NEXT_ACTION,
                )
        if expected_rows != saved_rows:
            raise _ActionableError(
                Check.DATA.explain(f"保存済みの表の全行が更新内容と一致しない: {target}"),
                next_action=_SAVED_ADD_MISMATCH_NEXT_ACTION,
            )

    rows = _locked_update(target, updater, verify=verify)
    saved_by_key = {_key(row): row for row in rows}
    digests = ",".join(issue_digest(issue_content(saved_by_key[_key(row)])) for row in additions)
    _outcome.report_success(f"指摘行を{len(additions)}件追加した: {target}（{len(rows)}件、照合値: {digests}）")
    return 0


def _row_index(row_id: int, row_count: int) -> int:
    if row_id < 1 or row_id > row_count:
        raise _ActionableError(
            Check.MISTAKE.explain(f"row-idが範囲外である: {row_id}（行数: {row_count}）"),
            next_action="`atk review-table show <PATH>`でrow-idを確認して指定し直す",
        )
    return row_id - 1


def _format_key_diagnostic(rows: list[list[str]], given: list[tuple[int, str]], matches: list[int]) -> str:
    requested = ", ".join(f"{COLUMNS[index]}={value}" for index, value in given) or "なし"
    candidate_rows = [rows[index] for index in matches] if matches else rows
    candidate_lines = [
        "  - " + ", ".join(f"{column}={value}" for column, value in zip(COLUMNS[:_KEY_COLUMN_COUNT], _key(row), strict=True))
        for row in candidate_rows
    ]
    candidates = "\n".join(candidate_lines) or "  - 候補行なし"
    return (
        f"指定された部分キー: {requested}\n"
        f"候補行（デコード済み）:\n{candidates}\n"
        "レビュー指摘管理表のセルはJSON文字列として保存されるため、キーにはデコード後の値を指定する。\n"
        "改行・記号を含む`location`は、シェルが改行や記号を解釈しないよう`--location-file <絶対パス>`で渡す。"
    )


def respond(
    path: str | Path,
    round_value: str,
    track: str,
    location: str,
    issue: str,
    response: str,
    no_response_reason: str,
    row_id: int | None = None,
    *,
    corrected_decision: str | None = None,
) -> int:
    target = _path(str(path))
    replacement = response.strip()
    reason = no_response_reason.strip()
    if replacement and reason:
        raise _ActionableError(
            Check.MISTAKE.explain("対応内容と対応不要理由は同時に指定できない"),
            next_action="--response-fileと--no-response-reason-fileのどちらか一方だけを指定する",
        )
    if not replacement and not reason:
        raise _ActionableError(
            Check.MISTAKE.explain("対応内容と対応不要理由のどちらも指定されていない"),
            next_action="--response-fileか--no-response-reason-fileのどちらか一方を指定する",
        )
    needed = "yes" if replacement else "no"
    reject_recheck_label(replacement or reason, "--response-file" if replacement else "--no-response-reason-file")
    if not replacement:
        _require_labels(reason, NO_RESPONSE_REASON_LABELS, "--no-response-reason-file")
        makers = _label_values(reason, "判断主体:")
        if len(makers) != 1 or makers[0] not in DECISION_MAKER_VALUES:
            raise _ActionableError(
                Check.MISTAKE.explain("--no-response-reason-fileの判断主体が正規値1件ではない"),
                next_action=f"判断主体: の行を1つ置き、値を{', '.join(DECISION_MAKER_VALUES)}から指定する",
            )
        targets = _label_values(reason, "移管先:")
        if targets and (len(targets) != 1 or not _TRANSFER_TARGET_RE.fullmatch(targets[0])):
            raise _ActionableError(
                Check.MISTAKE.explain("--no-response-reason-fileの移管先がWIのファイル名1件ではない"),
                next_action="移管先: の行を1つ置き、登録済みWIのファイル名（YYYYMMDD-HHMMSS-NNN.md）を書く",
            )
    track = _normalize_track(track)
    given = [
        (index, _normalized(value)) for index, value in enumerate((round_value, track, location, issue)) if _normalized(value)
    ]
    if row_id is not None and row_id < 1:
        raise _ActionableError(
            Check.MISTAKE.explain(f"row-idが1未満である: {row_id}"), next_action="row-idは1以上の整数で指定する"
        )
    if row_id is not None and given:
        raise _ActionableError(
            Check.MISTAKE.explain("row-idはround・track・location・issueと同時に指定できない"),
            next_action="--row-idか、--round・--track・--location-file・--issue-fileのどちらか一方で行を指定する",
        )

    def matches_key(row: list[str]) -> bool:
        key = _key(row)
        return all(
            key[column_index] == value
            or (column_index == 3 and requires_acceptance_result(row) and _normalized(row[3]) == value)
            for column_index, value in given
        )

    def updater(rows: list[list[str]]) -> list[list[str]]:
        if row_id is not None:
            matches = [_row_index(row_id, len(rows))]
        else:
            matches = [row_index for row_index, row in enumerate(rows) if matches_key(row)]
        if len(matches) != 1:
            diagnostic = _format_key_diagnostic(rows, given, matches)
            raise _ActionableError(
                Check.MISTAKE.explain(f"応答対象の複合キーが一意に解決できない: {len(matches)}件\n{diagnostic}"),
                next_action="`atk review-table show <PATH>`でrow-idを確認し、--row-idで指定し直す",
            )
        row = rows[matches[0]]
        if replacement:
            _require_labels(replacement, response_labels(row, "採用"), "--response-file")
        position = matches[0] + 1
        decision = decision_content(row)
        column = 5 if replacement else 6
        if _valid_verdicts(rows, position):
            # レビュー担当が判定した応答は変えない。変えると、古い判定のまま完了として数えられるため。
            # 同じ本文の再記録は、結果の分からない実行の再試行として表を変えずに受け付ける。
            if response_content(row[column]).strip() != (replacement or reason) or (
                corrected_decision is not None and corrected_decision.strip() != decision
            ):
                raise _ActionableError(
                    Check.DATA.explain(f"{_row_position(matches[0] + 1)}はレビュー担当の有効な判定があり、応答を変更できない"),
                    next_action=(
                        "判定が対応不十分・未対応なら、判定の行の末尾の`行<row-id>`が指す行へ応答する。"
                        "判定の後に修正を変えた場合も表の応答は変えない。変えた修正は、次の再レビューが"
                        "前回のレビューHEADからの修正差分として確かめる"
                    ),
                )
            unchanged.append(True)
            expected.append(row[column])
            return rows
        final_issue = row[3]
        if corrected_decision is not None:
            if not _is_repair_finding(row) or not decision or not (row[5].strip() or row[6].strip()):
                raise _ActionableError(
                    Check.MISTAKE.explain(f"{_row_position(position)}に訂正する採否と応答の組がない"),
                    next_action=(
                        "未応答の指摘は、採否だけを先に記録してください。検収後、応答だけを記録してください。"
                        f"\n入力例: atk review-table respond <表の絶対パス> --row-id {position}"
                        " --decision-file <採否本文の絶対パス>"
                    ),
                )
            decision = corrected_decision.strip()
            final_issue = issue_with_decision(row[3], decision)
        if _is_repair_finding(row) and not decision:
            raise _ActionableError(
                Check.MISTAKE.explain(f"{_row_position(position)}は採否が未記録のため、応答を記録できない"),
                next_action=(
                    "先に採否だけを記録し、検収後に同じ応答を記録する。前のroundの指摘でも採否を記録できる。"
                    f"\n入力例: atk review-table respond <表の絶対パス> --row-id {position}"
                    " --decision-file <採否本文の絶対パス>"
                ),
            )
        if decision:
            response_argument = ""
            if corrected_decision is not None:
                response_argument = (
                    " --response-file <応答本文>" if replacement else " --no-response-reason-file <対応不要理由本文>"
                )
            disposition = require_decision(rows, position, decision, response_argument=response_argument)
            actual = "採用" if replacement else "移管" if _label_values(reason, "移管先:") else "不採用"
            if actual != disposition:
                raise _ActionableError(
                    Check.MISTAKE.explain(f"{_row_position(position)}の応答は記録した採否（{disposition}）と一致しない"),
                    next_action="採否と応答を照合する。記録済みの採否も訂正する場合は--decision-fileと応答を同時に指定する",
                )
        if replacement:
            _require_similar_review_record(target, replacement, position)
        body = response_with_history(replacement or reason, row[5], row[6])
        expected.append(body)
        updated = [*rows]
        updated[matches[0]] = [*row[:3], final_issue, row[4], body if replacement else "", "" if replacement else body]
        return updated

    expected: list[str] = []
    unchanged: list[bool] = []
    _locked_update(target, updater)
    current_rows = _read(target)
    saved_rows = (
        [current_rows[row_id - 1]]
        if row_id is not None and 1 <= row_id <= len(current_rows)
        else [row for row in current_rows if matches_key(row)]
    )
    if len(saved_rows) != 1:
        raise _ActionableError(
            Check.DATA.explain(f"更新した行を保存済みの表から一意に解決できない: {len(saved_rows)}件"),
            next_action=_SAVED_UNRESOLVED_NEXT_ACTION,
        )
    saved_row = saved_rows[0]
    saved_body = saved_row[5] if needed == "yes" else saved_row[6]
    expected_body = expected[0]
    if _body_match.verdict(expected_body, saved_body) != "一致":
        position = _body_match.first_difference(expected_body, saved_body)
        column = "response" if needed == "yes" else "no_response_reason"
        raise _ActionableError(
            Check.DATA.explain(
                f"保存本文が送信元本文と一致しない: {target}\n"
                f"不一致の列: {column}\n"
                f"最初の差異: {position}文字目\n"
                f"送信元本文:\n{expected_body}\n"
                f"保存本文:\n{saved_body}"
            ),
            next_action=_SAVED_RESPONSE_MISMATCH_NEXT_ACTION,
        )
    if unchanged:
        _outcome.report_success(f"判定済みの行と同じ応答のため、表を変更しなかった: {target}")
    else:
        _outcome.report_success(f"応答欄を更新した: {target}")
    return 0


def record_decision(path: str | Path, row_id: int, body: str) -> int:
    """実行レビューの指摘へ採否を記録し、続く応答に要る項目を成功の出力へ添える。  pyfltr: allow-comment

    採否が空の行には、roundと応答の有無によらず初めての採否を記録できる。
    別の行の再確認で現在のroundが進んでも、採否のない指摘を残さないため。
    応答がある行は、応答に合う採否だけを受け付ける。記録済みの採否の書き換えは、
    応答のない現在のroundの行に限る。前のroundの記録と、応答と組になった採否を変えさせないため。
    """
    target = _path(str(path))
    recorded: list[tuple[list[str], str]] = []

    def update(rows: list[list[str]]) -> list[list[str]]:
        index = _row_index(row_id, len(rows))
        row = rows[index]
        _require_repair_finding(row, row_id)
        answered = response_disposition(row)
        if decision_content(row):
            if answered is not None:
                raise _ActionableError(
                    Check.MISTAKE.explain(f"{_row_position(row_id)}は採否と応答を記録済みのため、採否だけを変更できない"),
                    next_action=(
                        "判定前に訂正する場合は、--decision-fileと対応する応答（--response-fileか"
                        "--no-response-reason-file）を同時に指定する"
                    ),
                )
            current = _current_round(rows, row[1])
            row_round = int(_normalized(row[0]))
            if row_round < current:
                raise _ActionableError(
                    Check.MISTAKE.explain(
                        f"{_row_position(row_id)}はラウンド{row_round}の採否を記録済みで、同じtrackの現在のroundは{current}のため、"
                        "採否を変更できない"
                    ),
                    next_action=(
                        "記録済みの採否のまま、`atk review-table respond <表の絶対パス> "
                        f"--row-id {row_id} --response-file <応答本文>`"
                        "（不採用・移管は--no-response-reason-file）で応答を記録する。"
                        "前のroundの採否は変えない"
                    ),
                )
        disposition = require_decision(rows, row_id, body)
        if answered is not None and answered != disposition:
            raise _ActionableError(
                Check.MISTAKE.explain(
                    f"{_row_position(row_id)}の採否（{disposition}）は記録済みの応答（{answered}）と一致しない"
                ),
                next_action="記録済みの応答に合う採否（対応内容なら採用、対応不要理由なら不採用か移管）を記録する",
            )
        updated = rows.copy()
        updated[index] = [*row[:3], issue_with_decision(row[3], body.strip()), *row[4:]]
        recorded.append((updated[index], disposition))
        return updated

    _locked_update(target, update)
    _outcome.report_success(f"修正前の採否を記録した: {target}・{_row_position(row_id)}")
    row, disposition = recorded[0]
    if response_disposition(row) is None:
        print(_response_requirements(target, row_id, row, disposition))
    return 0


def _response_requirements(table: Path, row_id: int, row: list[str], disposition: str) -> str:
    labels = "、".join(response_labels(row, disposition))
    if disposition != "採用":
        transfer = "。移管は`移管先:`へ登録済みWIのファイル名を1件書く" if disposition == "移管" else ""
        return f"次の応答（--no-response-reason-file）に要る行頭ラベル: {labels}{transfer}"
    record = _similar_review.record_path(table)
    heading = _similar_review.section_heading(row_id)
    return (
        f"次の応答（--response-file）に要る行頭ラベル: {labels}\n"
        f"{SIMILAR_REVIEW_LABEL}が1以上なら、応答の前に{record}へ`{heading}`の節を置く"
    )


def recheck(path: str | Path, row_id: int, round_value: str, verdict: str, remaining_issue: str = "") -> int:
    target = _path(str(path))
    normalized_round = _normalized(round_value)
    if _ROUND_RE.match(normalized_round) is None or int(normalized_round) < 2:
        raise _ActionableError(
            Check.MISTAKE.explain("再確認のroundは2以上の整数が必要である"),
            next_action="--roundへ現在の再レビューのラウンド番号を指定する",
        )
    if verdict not in RECHECK_VERDICTS:
        raise _ActionableError(
            Check.MISTAKE.explain(f"再確認の判定が正規値ではない: {verdict}"),
            next_action=f"--verdictを{', '.join(RECHECK_VERDICTS)}から指定する",
        )
    if verdict == RECHECK_DONE and remaining_issue:
        raise _ActionableError(
            Check.MISTAKE.explain(f"判定{RECHECK_DONE}には残る問題を書かない"), next_action="--issue-fileを外して再実行する"
        )
    if verdict != RECHECK_DONE and not remaining_issue:
        raise _ActionableError(
            Check.MISTAKE.explain(f"判定{verdict}には残る問題の本文が必要である"),
            next_action=(
                f"--issue-fileへ`{SIMILAR_REVIEW_LABEL}`の行と残る問題を書いて再実行する。"
                f"今回のroundへ`{REREGISTERED_CLASSIFICATION}`の指摘行をこのコマンドが登録する"
            ),
        )
    round_number = int(normalized_round)
    recorded: list[tuple[int, str, str, int | None]] = []

    def updater(rows: list[list[str]]) -> list[list[str]]:
        index = _row_index(row_id, len(rows))
        row = rows[index]
        if int(_normalized(row[0])) >= round_number:
            raise _ActionableError(
                Check.MISTAKE.explain(f"{_row_position(row_id)}は前のラウンドの指摘ではない"),
                next_action="再確認は現在のラウンドより前の指摘行へ記録する",
            )
        if row[2].strip().startswith(_OWN_RECORD_PREFIX):
            raise _ActionableError(
                Check.MISTAKE.explain(f"{_row_position(row_id)}は担当の記録でありレビュー担当の指摘ではない"),
                next_action="再確認はレビュー担当の指摘行だけへ記録する",
            )
        column = _response_column(row)
        if column is None:
            raise _ActionableError(
                Check.MISTAKE.explain(f"{_row_position(row_id)}は未応答である"),
                next_action="レビューイーの応答の記録を待ってから再確認する。未応答の指摘は未解決として扱う",
            )
        _require_current_round(rows, row[1], round_number)
        updated = [[*existing] for existing in rows]
        carried_id = _carried_row_id(rows, row_id, round_number, row[1])
        withdrawn = withdrawn_reason(row_id, round_number)
        if carried_id is not None:
            carried = updated[carried_id - 1]
            if carried[5].strip() or (carried[6].strip() and carried[6] != withdrawn):
                raise _ActionableError(
                    Check.MISTAKE.explain(
                        f"{_row_position(carried_id)}は応答済みのため、ラウンド{round_number}の判定を記録し直せない"
                    ),
                    next_action="次のroundの再確認で、応答済みの行の判定を記録する",
                )
        block = f"{RECHECK_LABEL} ラウンド{round_number} {verdict}"
        if verdict == RECHECK_DONE:
            if carried_id is not None:
                updated[carried_id - 1][6] = withdrawn
        else:
            require_carried_issue(remaining_issue, "--issue-file", track=row[1])
            issue = mark_issue(carried_issue(remaining_issue, row_id), row[1], row[2])
            if carried_id is None:
                updated.append([normalized_round, row[1], row[2], issue, row[4], "", ""])
                carried_id = len(updated)
            else:
                updated[carried_id - 1][3:7] = [issue, row[4], "", ""]
            block += f" 行{carried_id}"
        receipt = bind_recheck(block, row_id, row[column])
        updated[index][column] = f"{row[column]}\n{receipt}"
        recorded.append((column, receipt, block, None if verdict == RECHECK_DONE else carried_id))
        return updated

    _locked_update(target, updater)
    saved_rows = _read(target)
    saved = saved_rows[row_id - 1]
    if not recorded or not saved[recorded[0][0]].endswith(recorded[0][1]):
        raise _ActionableError(
            Check.DATA.explain(f"再確認の保存を確認できない: {target}"), next_action=_SAVED_UNRESOLVED_NEXT_ACTION
        )
    carried_digest = (
        f"、照合値: {issue_digest(issue_content(saved_rows[recorded[0][3] - 1]))}" if recorded[0][3] is not None else ""
    )
    _outcome.report_success(f"再確認を記録した: {target}（{_row_position(row_id)}、{recorded[0][2]}{carried_digest}）")
    return 0


def _carried_row_id(rows: list[list[str]], origin_row_id: int, round_value: int, track: str) -> int | None:
    return next(
        (
            candidate
            for candidate in range(1, len(rows) + 1)
            if _is_carried_row(rows, candidate, origin_row_id, round_value, track)
        ),
        None,
    )


def _recheck_state(rows: list[list[str]], round_value: int, track: str) -> tuple[int, list[int], dict[str, int]] | None:
    selection = _latest_recheck_candidates(rows, round_value, track)
    if selection is None:
        return None
    latest, row_ids = selection
    pending: list[int] = []
    counts: dict[str, int] = dict.fromkeys(RECHECK_VERDICTS, 0)
    for row_id in row_ids:
        valid = [entry for entry in _valid_verdicts(rows, row_id) if entry[0] <= round_value]
        if not valid:
            pending.append(row_id)
            continue
        newest = max(entry[0] for entry in valid)
        counts[[entry for entry in valid if entry[0] == newest][-1][1]] += 1
    return latest, pending, counts


def _summary_rows(path: str | Path) -> list[list[str]]:
    rows = _read(_path(str(path)))
    _validate_rows(rows, require_responses=False)
    return rows


def _round_numbers(rows: list[list[str]], track: str) -> _RoundNumbers:
    current_round = _current_round(rows, track)
    return {"current_round": current_round, "next_round": current_round + 1}


def summary(path: str | Path, round_value: int, *, track: str = "exec-review") -> _Summary:
    if round_value < 1:
        raise _ActionableError(
            Check.MISTAKE.explain("roundは1以上の整数で指定する"), next_action="現在のレビューの--roundを指定して再実行する"
        )
    rows = _summary_rows(path)
    track = _normalize_track(track)
    selected = [row for row in rows if _normalized(row[0]) == str(round_value) and row[1] == track]
    unanswered = sum(
        (not row[5].strip() and not row[6].strip())
        or (
            bool(row[5].strip())
            and requires_acceptance_result(row)
            and not any(_label_values(response_content(row[5]), ACCEPTANCE_RESULT_LABEL))
        )
        for row in selected
    )
    result: _Summary = {
        **_round_numbers(rows, track),
        "round": round_value,
        "track": track,
        "total_count": len(selected),
        "unanswered_count": unanswered,
        "answered_count": len(selected) - unanswered,
    }
    recheck_state = _recheck_state(rows, round_value, track)
    if recheck_state is not None:
        result["recheck_round"], result["recheck_pending_row_ids"], result["recheck_counts"] = recheck_state
        result["recheck_pending_count"] = len(recheck_state[1])
    previous: dict[int, list[int]] = {}
    if selected:
        for row_id, row in enumerate(rows, start=1):
            previous_round = int(_normalized(row[0]))
            if row[1] == track and previous_round < round_value:
                previous.setdefault(previous_round, []).append(row_id)
    if previous:
        result["previous_findings"] = [
            {"round": previous_round, "row_ids": row_ids} for previous_round, row_ids in sorted(previous.items())
        ]
        result["history_command"] = shlex.join(
            ["atk", "review-table", "show", str(_path(str(path))), f"--track={track}", "--format=jsonl"]
        )
        result["repetition_guidance"] = (
            "過去の指摘・応答と今回の指摘を読み、"
            "agent-toolkit/skills/exec-review/SKILL.md「反復原因の判定」と"
            "agent-basics/skills/reviewee-standards/SKILL.md「同じ指摘の反復」に従い、"
            "違反規定と発生条件を比較して反復原因を判定する"
        )
    return result


def _require_similar_review_record(table: Path, response: str, row_id: int) -> None:
    count = int(_label_values(response, SIMILAR_REVIEW_LABEL)[0])
    if count == 0 or row_id in _similar_review.recorded_rows(table):
        return
    record = _similar_review.record_path(table)
    heading = _similar_review.section_heading(row_id)
    raise _ActionableError(
        Check.MISTAKE.explain(f"{SIMILAR_REVIEW_LABEL}が{count}件だが、類似見直しの記録に`{heading}`の節が無い: {record}"),
        next_action=(
            f"{record}へ`{heading}`の節を置き、検索した語と範囲、確かめた箇所ごとのパスか操作と判定"
            "（同じ原因あり・修正済み／該当なし）を書いてから、同じコマンドを再実行する"
        ),
    )


def show(
    path: str | Path,
    track: str | None = None,
    output_format: str = "tsv",
    round_value: int | None = None,
    *,
    row_id: int | None = None,
    field: str | None = None,
) -> int:
    if field is not None and (row_id is None or output_format != "tsv"):
        raise _ActionableError(
            Check.MISTAKE.explain("本文の取得には--row-idとtsv出力形式が必要である"),
            next_action="`atk review-table show <PATH> --row-id <ROW_ID> --field response`で本文を取得する",
        )
    if field is not None and field not in ("decision", "response", "no-response-reason"):
        raise _ActionableError(
            Check.MISTAKE.explain(f"本文の指定が正規値ではない: {field}"),
            next_action="--fieldにdecision、response、no-response-reasonのいずれかを指定する",
        )
    if output_format == "summary":
        if row_id is not None:
            raise _ActionableError(
                Check.MISTAKE.explain("summaryとrow-idは同時に指定できない"),
                next_action="件数の取得は--row-idを外して再実行する",
            )
        summary_track = track or "exec-review"
        if round_value is None:
            print(json.dumps(_round_numbers(_summary_rows(path), _normalize_track(summary_track)), ensure_ascii=False))
        else:
            print(json.dumps(summary(path, round_value, track=summary_track), ensure_ascii=False))
        return 0
    target = _path(str(path))
    text = _read_table_text(target)
    rows = _parse_text(text)
    if row_id is not None:
        _row_index(row_id, len(rows))
    if track is not None and track not in _TRACK_READ_VALUES:
        raise _ActionableError(
            Check.MISTAKE.explain(f"trackが正規値ではない: {track}"),
            next_action=f"trackを{', '.join(TRACK_VALUES)}のいずれかで指定し直す",
        )
    track = _normalize_track(track) if track is not None else None
    selected = [
        (saved_row_id, raw_line, row)
        for saved_row_id, (raw_line, row) in enumerate(rows, start=1)
        if (row_id is None or row_id == saved_row_id)
        and (track is None or row[1] == track)
        and (round_value is None or row[0] == str(round_value))
    ]
    if field is not None:
        if not selected:
            raise _ActionableError(
                Check.MISTAKE.explain("指定行はtrack・roundの表示条件に一致しない"),
                next_action="--trackと--roundを外して同じ--row-idで再実行する",
            )
        row = selected[0][2]
        print(decision_content(row) if field == "decision" else response_content(row[COLUMNS.index(field)]), end="")
        return 0
    parsed_rows = [row for _, row in rows]
    recorded = _similar_review.recorded_rows(target)
    record = str(_similar_review.record_path(target))
    if output_format == "tsv":
        for saved_row_id, raw_line, row in selected:
            if issue_content(row) != row[3] or uses_versioned_response(row):
                shown = display_row(parsed_rows, saved_row_id)
                print(f"{saved_row_id}\t" + "\t".join(json.dumps(value, ensure_ascii=False) for value in shown))
            else:
                print(f"{saved_row_id}\t{raw_line}", end="")
        for saved_row_id, _, _row in selected:
            if saved_row_id in recorded:
                heading = _similar_review.section_heading(saved_row_id)
                print(f"行{saved_row_id}の類似見直しの記録: {record} の`{heading}`", file=sys.stderr)
        return 0
    for saved_row_id, _, _row in selected:
        row = display_row(parsed_rows, saved_row_id)
        item: dict[str, object] = {"row-id": saved_row_id, **dict(zip(COLUMNS, row, strict=True))}
        if saved_row_id in recorded:
            item["similar-review"] = {"path": record, "section": _similar_review.section_heading(saved_row_id)}
        print(json.dumps(item, ensure_ascii=False))
    return 0

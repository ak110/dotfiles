"""レビュー指摘管理表の列・ラベル・本文の書式を定め、表の本文を解析・検証する。

ファイルの読み書きと排他制御は`review_table`、`atk review-table`の引数の解析は`review_table_cli`が扱う。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid

from agent_toolkit._common import next_action as _next_action

_ActionableError = _next_action.ActionableError


COLUMNS = (
    "round",
    "track",
    "location",
    "issue",
    "level",
    "response",
    "no-response-reason",
)
COLUMN_LABELS = (
    "ラウンド",
    "系統",
    "箇所",
    "指摘内容",
    "指摘レベル",
    "対応内容",
    "対応不要理由",
)
"""`COLUMNS`の各列を画面へ表示する日本語の列名。"""
_COLUMN_COUNT = len(COLUMNS)

_LEGACY_WIDE_COLUMN_COUNT = 8
_KEY_COLUMN_COUNT = 4
TRACK_VALUES = ("plan-review", "exec-review", "plan-conformance", "independent")
_TRACK_ALIASES = {"implementation-review": "exec-review"}
_TRACK_READ_VALUES = (*TRACK_VALUES, *_TRACK_ALIASES)
_TRACK_INPUT_VALUES = ("exec-review",)
LEVEL_VALUES = ("要件", "仕様", "詳細", "実装")
_RECOVERY_GUIDANCE = (
    f"期待列数は{_COLUMN_COUNT}、trackの位置はroundの直後、"
    f"levelの位置はissueの直後、levelの正規値集合は{', '.join(LEVEL_VALUES)}、"
    f"trackの正規値集合は{', '.join(TRACK_VALUES)}。"
    "implementation-reviewはexec-reviewとして読み取る。"
    f"保存済み{_LEGACY_WIDE_COLUMN_COUNT}列形式はresponse-neededを読み込みの対象から外す。"
    f"保存済み{_COLUMN_COUNT}列形式のうち5列目がyes/noの値域を持つ行は旧形式とみなし、"
    "levelを空としてresponse-neededを読み込みの対象から外す"
)
_FIX_FORMAT_NEXT_ACTION = f"表を次の形式へ直して再実行する。{_RECOVERY_GUIDANCE}"
_FIX_ROW_NEXT_ACTION = "`atk review-table show <PATH>`で該当行を確認し、表を直して再実行する"
# 応答本文の必須ラベル。各ラベルに書く内容は  # pyfltr: allow-comment
# `agent-toolkit:exec-review/references/review-record-response.md`が定める。  # pyfltr: allow-comment
# 類似見直しを終えた件数と不採用の根拠を記録時点で書かせるため、列を増やさず本文の行頭ラベルで表す。
# 書く欄は増えるほど記録が遅くなるため、類似見直しは文章でなく件数だけを書かせる。
SIMILAR_REVIEW_LABEL = "類似見直し完了件数:"
ACCEPTANCE_RESULT_LABEL = "検収結果:"
CAUSE_AXES_LABEL = "同じ原因の軸:"
LEGACY_RESPONSE_LABELS = ("違反を確認した規定:", SIMILAR_REVIEW_LABEL, "採用する修正範囲:", "採用しない修正方針:")
RESPONSE_LABELS = (*LEGACY_RESPONSE_LABELS, ACCEPTANCE_RESULT_LABEL)
NO_RESPONSE_REASON_LABELS = ("根拠の所在:", "判断主体:")
DECISION_MAKER_VALUES = ("メイン", "レーン担当", "統括", "ユーザー", "レビュー担当")
_TRANSFER_TARGET_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
_LABEL_DEFINITION = "`agent-toolkit:exec-review/references/review-record-response.md`「指摘への応答と採否の書式」"


ACCEPTANCE_LABEL = "検収:"
ISSUE_LABELS = (SIMILAR_REVIEW_LABEL, ACCEPTANCE_LABEL)
_COUNT_RE = re.compile(r"[0-9]+")
CLASSIFICATION_LABEL = "区分:"
CLASSIFICATION_VALUES = ("前回から残存", "修正に起因", "前回の見落とし", "新しい変更", "要求追加")
_ISSUE_LABEL_DEFINITION = "`agent-toolkit:exec-review-reviewer/SKILL.md`「レビュー指摘管理表への登録」"
# レビュー担当の指摘ではない担当の記録の書き出し（`agent-toolkit:exec-review/SKILL.md`「指摘管理表」）。
# この行は指摘本文の必須ラベルと再確認の対象外とする。
_OWN_RECORD_PREFIX = "担当の記録:"
# 再レビューでレビュー担当が前回の指摘行の応答を確かめた判定。応答のある列の末尾へ1行ずつ追記する。
# 対応不十分・未対応の詳細は`recheck`が現在のroundへ登録する行に書くため、判定の行には根拠の文章を書かせず、
# 登録した行の識別子だけを書く。登録先の行をレビュー担当に選ばせると、別の指摘の行を指しても収束と判定できたため、
# 登録はこのCLIだけが行い、登録した行へ元の指摘の識別子（`元の指摘: 行<row-id>`）を書く。
RECHECK_LABEL = "再確認:"
RECHECK_VERDICTS = ("完了", "対応不十分", "未対応")
RECHECK_DONE = RECHECK_VERDICTS[0]
REREGISTERED_CLASSIFICATION = "前回から残存"
ORIGIN_LABEL = "元の指摘:"

_RECHECK_LINE_RE = re.compile(
    rf"{RECHECK_LABEL} ラウンド([1-9][0-9]*) (?:({RECHECK_DONE})|({'|'.join(RECHECK_VERDICTS[1:])}) 行([1-9][0-9]*))"
)
_ORIGIN_LINE_RE = re.compile(rf"{ORIGIN_LABEL} 行([1-9][0-9]*)")
_YES_VALUES = frozenset({"yes", "true", "1", "required", "対応要"})
_NO_VALUES = frozenset({"no", "false", "0", "not-required", "対応不要"})
_WHITESPACE_RE = re.compile(r"\s+")
_ROUND_RE = re.compile(r"^[1-9][0-9]*$")


def _cell(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _row_position(row_id: int) -> str:
    return f"row-id {row_id}"


def _physical_position(line: int, column: int | None = None) -> str:
    position = f"物理行番号 {line}"
    return position if column is None else f"{position}、列番号 {column}"


def _decode_cell(value: str, *, line: int, column: int) -> str:
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, TypeError) as error:
        raise ValueError(f"{_physical_position(line, column)}がJSON文字列ではない") from error
    if not isinstance(decoded, str):
        raise ValueError(f"{_physical_position(line, column)}が文字列ではない")
    return decoded


def _normalize_track(value: str) -> str:
    """レビューtrackの読み取り互換値を正規値へ変換する。"""
    return _TRACK_ALIASES.get(value, value)


def _drop_legacy_response_needed(row: list[str]) -> list[str]:
    """保存済みの旧形式から`response-needed`列を除き、現行の7列へそろえる。

    列数が8の行は`level`と`response-needed`の双方を持つ旧形式である。
    列数が7の行は現行形式と、`level`を持たない旧形式のいずれかであり、5列目の値域で判別する。
    5列目が`level`の正規値であれば現行形式、yes/noの値域であれば旧形式とする。
    5列目が空の行は、残る2列が空であれば両解釈が同じ値へ帰着するため現行形式として扱い、
    いずれかが埋まっていればlevelを空とする現行形式と確定する。
    """
    if len(row) == _LEGACY_WIDE_COLUMN_COUNT:
        return [*row[:5], *row[6:]]
    fifth = _normalized(row[4]).casefold()
    if fifth in _YES_VALUES or fifth in _NO_VALUES:
        return [*row[:4], "", *row[5:]]
    return row


def _decode_text(text: str) -> list[tuple[str, list[str]]]:
    """Raw TSVを検証し、元の行と、旧形式の列を現行の7列へそろえたデコード済み行を対応づけて返す。

    trackの読み取り互換値は変換しない。
    """
    rows: list[tuple[str, list[str]]] = []
    for line_number, raw_line in enumerate(text.splitlines(keepends=True), start=1):
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        cells = line.split("\t")
        if len(cells) not in (_COLUMN_COUNT, _LEGACY_WIDE_COLUMN_COUNT):
            raise _ActionableError(
                f"{_physical_position(line_number)}の列数が{_COLUMN_COUNT}ではない: {len(cells)}",
                next_action=_FIX_FORMAT_NEXT_ACTION,
            )
        row = [_decode_cell(cell, line=line_number, column=index) for index, cell in enumerate(cells, start=1)]
        rows.append((raw_line, _drop_legacy_response_needed(row)))
    return rows


def _parse_text(text: str) -> list[tuple[str, list[str]]]:
    rows = _decode_text(text)
    for _raw_line, row in rows:
        row[1] = _normalize_track(row[1])
    return rows


def display_rows(text: str) -> list[list[str]]:
    """表示のために、レビュー指摘管理表の本文を`COLUMNS`の順の7列の行へ解析して返す。

    保存済みの旧形式は現行の7列へそろえ、trackは記録された値のまま返す。
    形式が不正な表は`ValueError`を送出し、表示側が表として描画しない扱いを選ぶ。
    """
    rows = [row for _raw_line, row in _decode_text(text)]
    return [display_row(rows, row_id) for row_id in range(1, len(rows) + 1)]


def _label_values(body: str, label: str) -> list[str]:
    return [line.strip()[len(label) :].strip() for line in body.splitlines() if line.strip().startswith(label)]


def response_state(row: list[str]) -> str:
    if row[5].strip():
        return "adopted"
    if not row[6].strip():
        return "unanswered"
    targets = _label_values(row[6], "移管先:")
    if len(targets) == 1 and _TRANSFER_TARGET_RE.fullmatch(targets[0]):
        return "transferred"
    return "rejected"


def rejection_reason_class(body: str) -> str:
    makers = _label_values(body, "判断主体:")
    if len(makers) != 1 or makers[0] not in DECISION_MAKER_VALUES:
        return "判断主体不明"
    return "レビュー担当の前提の誤り・撤回" if makers[0] == "レビュー担当" else "判断による見送り"


def _normalized(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", value).strip())


def _key(row: list[str]) -> tuple[str, str, str, str]:
    return (
        _normalized(row[0]),
        _normalized(row[1]),
        _normalized(row[2]),
        _normalized(issue_content(row)),
    )


def _validate_rows(rows: list[list[str]], *, require_responses: bool = False, require_decisions: bool = False) -> None:
    """表の行の形式を検査する。  pyfltr: allow-comment

    `require_decisions`は、応答があり採否がない実行レビューの指摘を拒否する。
    更新の前後の検査には使わない。採否がない応答を持つ既存の表でも、採否の記録で直せるようにするため。
    """
    keys: set[tuple[str, str, str, str]] = set()
    for index, row in enumerate(rows, start=1):
        if len(row) != _COLUMN_COUNT:
            raise _ActionableError(
                f"{_row_position(index)}の列数が{_COLUMN_COUNT}ではない", next_action=_FIX_FORMAT_NEXT_ACTION
            )
        if any(not _normalized(value) for value in row[:_KEY_COLUMN_COUNT]):
            raise _ActionableError(f"{_row_position(index)}の先頭4列は空にできない", next_action=_FIX_ROW_NEXT_ACTION)
        if _ROUND_RE.match(_normalized(row[0])) is None:
            raise _ActionableError(f"{_row_position(index)}のラウンドが1以上の整数ではない", next_action=_FIX_ROW_NEXT_ACTION)
        if row[1] not in TRACK_VALUES:
            raise _ActionableError(f"{_row_position(index)}のtrackが正規値ではない", next_action=_FIX_FORMAT_NEXT_ACTION)
        if row[4] and row[4] not in LEVEL_VALUES:
            raise _ActionableError(f"{_row_position(index)}のlevelが正規値ではない", next_action=_FIX_FORMAT_NEXT_ACTION)
        key = _key(row)
        if key in keys:
            raise _ActionableError(f"{_row_position(index)}の先頭4列が重複している", next_action=_FIX_ROW_NEXT_ACTION)
        keys.add(key)
        response = row[5].strip()
        reason = row[6].strip()
        if response and reason:
            raise _ActionableError(
                f"{_row_position(index)}は対応内容と対応不要理由を同時に持てない",
                next_action=f"`atk review-table respond <PATH> --row-id {index}`で対応内容か対応不要理由の一方だけを記録し直す",
            )
        if require_responses and not response and not reason:
            raise _ActionableError(
                f"{_row_position(index)}が未応答である",
                next_action=(
                    f"`atk review-table respond <PATH> --row-id {index}`へ--response-fileか"
                    "--no-response-reason-fileを指定して応答する"
                ),
            )
    if require_decisions and (undecided := undecided_response_rows(rows)):
        raise _ActionableError(
            f"応答があり採否が無い実行レビューの指摘がある: {'、'.join(_row_position(row_id) for row_id in undecided)}",
            next_action=undecided_next_action(undecided),
        )


def undecided_next_action(row_ids: list[int]) -> str:
    return (
        f"各行へ`atk review-table respond <PATH> --row-id <ROW_ID> --decision-file <採否本文>`で、"
        f"記録済みの応答に合う採否（対応内容なら採用、対応不要理由なら不採用か移管）を記録する（対象: "
        f"{'、'.join(_row_position(row_id) for row_id in row_ids)}）。記録済みの応答と判定は変わらない"
    )


_LABEL_PURPOSES = {
    SIMILAR_REVIEW_LABEL: "類似見直しの件数は、同じ原因を持つ別の箇所の修正漏れを減らすために求める",
    ACCEPTANCE_LABEL: "検収は、修正前に決めた条件で直ったことを確かめられるようにするために求める",
    ACCEPTANCE_RESULT_LABEL: "検収結果は、修正前に決めた検収の条件で直ったことを示すために求める",
    CAUSE_AXES_LABEL: (
        "前回から残存の指摘は反例ごとに直すと別の入力・状態で再び残るため、欠陥が依存する軸"
        "（入力・状態・組合せ・所在）と各軸で確かめた値を求める"
    ),
}


def _require_labels(body: str, labels: tuple[str, ...], option: str, definition: str = _LABEL_DEFINITION) -> None:
    lines = [line.strip() for line in body.splitlines()]
    missing = [label for label in labels if not any(line.startswith(label) and line[len(label) :].strip() for line in lines)]
    if missing:
        purposes = "".join(f"{_LABEL_PURPOSES[label]}。" for label in missing if label in _LABEL_PURPOSES)
        raise _ActionableError(
            f"{option}の本文に必須ラベルが無いか、ラベルの後の記述が空である: {'、'.join(missing)}",
            next_action=(
                purposes + "欠けたラベルを行頭に置いて同じ行へ内容を書き、同じコマンドを再実行する。"
                f"各ラベルに書く内容は{definition}が定める"
            ),
        )
    if SIMILAR_REVIEW_LABEL in labels:
        counts = _label_values(body, SIMILAR_REVIEW_LABEL)
        if len(counts) != 1 or _COUNT_RE.fullmatch(counts[0]) is None:
            raise _ActionableError(
                f"{option}の{SIMILAR_REVIEW_LABEL}が整数1件ではない",
                next_action=f"{SIMILAR_REVIEW_LABEL} の行を1つ置き、類似見直しで確かめた箇所の件数を整数だけで書く",
            )


def _issue_labels(track: str) -> tuple[str, ...]:
    return ISSUE_LABELS if track == "exec-review" else (SIMILAR_REVIEW_LABEL,)


def _require_issue_description(issue: str, option: str, *, track: str) -> None:
    labels = (*_issue_labels(track), CLASSIFICATION_LABEL, ORIGIN_LABEL)
    if track == "exec-review":
        issue = issue.removesuffix(_ISSUE_MARKER)
    if not any(line.strip() and not line.strip().startswith(labels) for line in issue.splitlines()):
        raise _ActionableError(
            f"{option}の本文にラベルの行のほかの記述が無い",
            next_action="違反した規約・契約、観測した事象、本来の結果を書いた行を加えて同じコマンドを再実行する",
        )


def _require_issue_labels(location: str, issue: str, round_value: str, option: str, *, track: str) -> None:
    if location.strip().startswith(_OWN_RECORD_PREFIX):
        return
    _require_labels(issue, _issue_labels(track), option, _ISSUE_LABEL_DEFINITION)
    _require_issue_description(issue, option, track=track)
    values = _label_values(issue, CLASSIFICATION_LABEL)
    if REREGISTERED_CLASSIFICATION in values:
        raise _ActionableError(
            f"{option}の区分{REREGISTERED_CLASSIFICATION}はaddでは登録できない",
            next_action=(
                "前回の指摘が残る場合は`atk review-table recheck <PATH> --row-id <前回の指摘の行> --round <現在のround> "
                "--verdict <対応不十分|未対応> --issue-file <残る問題の本文>`で記録する。"
                "区分と元の指摘の行を書いた指摘行をrecheckが登録する"
            ),
        )
    normalized_round = _normalized(round_value)
    if _ROUND_RE.match(normalized_round) is None or int(normalized_round) < 2:
        return
    if len(values) != 1 or values[0] not in CLASSIFICATION_VALUES:
        raise _ActionableError(
            f"{option}の本文に2回目以降のラウンドで必須の区分が1件ない",
            next_action=(
                f"{CLASSIFICATION_LABEL} の行を1つ置き、値を{', '.join(CLASSIFICATION_VALUES)}のいずれか1つだけにする。"
                f"各区分の意味は{_ISSUE_LABEL_DEFINITION}が定める"
            ),
        )


def classification(issue: str) -> str | None:
    values = _label_values(issue, CLASSIFICATION_LABEL)
    return values[0] if len(values) == 1 else None


_ISSUE_MARKER = "\n<!-- review-issue-v2:acceptance -->"
_DECISION_MARKER = "\n<!-- review-decision:"


def _split_decision(issue: str) -> tuple[str, str]:
    finding, marker, encoded = issue.rpartition(_DECISION_MARKER)
    if not marker or not encoded.endswith(" -->") or "\n" in encoded:
        return issue, ""
    try:
        decision = json.loads(encoded.removesuffix(" -->"))
    except ValueError:
        return issue, ""
    return (finding, decision) if isinstance(decision, str) else (issue, "")


def decision_content(row: list[str]) -> str:
    return _split_decision(row[3])[1]


def issue_with_decision(issue: str, decision: str) -> str:
    finding, _ = _split_decision(issue)
    return f"{finding}{_DECISION_MARKER}{_cell(decision)} -->"


def _uses_acceptance_contract(track: str, location: str) -> bool:
    return track == "exec-review" and not location.strip().startswith(_OWN_RECORD_PREFIX)


def mark_issue(issue: str, track: str, location: str) -> str:
    if _uses_acceptance_contract(track, location):
        return issue.removesuffix(_ISSUE_MARKER) + _ISSUE_MARKER
    return issue


def requires_acceptance_result(row: list[str]) -> bool:
    return _uses_acceptance_contract(_normalize_track(row[1]), row[2]) and _split_decision(row[3])[0].endswith(_ISSUE_MARKER)


def issue_content(row: list[str]) -> str:
    issue, _ = _split_decision(row[3])
    return issue.removesuffix(_ISSUE_MARKER) if _uses_acceptance_contract(_normalize_track(row[1]), row[2]) else issue


def issue_key(issue: str) -> str:
    return issue.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


ISSUE_DIGEST_LENGTH = 16


def issue_digest(issue: str) -> str:
    """`add`と`recheck`の受領行へ出す指摘本文の照合値。

    採否集計は、本文を変数展開や任意のスクリプトで作った登録でも、表の行の本文から作った値と突き合わせて担当へ帰属する。
    本文そのものを出すと受領行が本文の量で伸び、指摘が会話へ再掲されるため、固定長の値にする。
    pyfltr: allow-comment
    """
    return hashlib.sha256(issue_key(issue).encode()).hexdigest()[:ISSUE_DIGEST_LENGTH]


# 拒否文・成功の出力・`--help`は採否のラベルをこの並びから組み立て、検査と別の一覧を持たない。  pyfltr: allow-comment
RELATED_ROW_LABEL = "同一論点の前回行:"
DECISION_LABELS = (
    "採否:",
    "判定対象:",
    "発生条件と頻度:",
    "最大の影響:",
    "処置量:",
    "比較の根拠:",
    RELATED_ROW_LABEL,
)
METHOD_REVIEW_LABELS = ("維持:", "縮小:", "置換:", "保つ要求:", "方式の結論:")
DISPOSITION_VALUES = ("採用", "不採用", "移管")
SCOPE_VALUES = ("元の要件・完成条件の未達", "通常利用での実害", "追加改善", "追加要求")
_RELATED_ROW_RE = re.compile(r"行[1-9][0-9]*")


def _label_defects(body: str, labels: tuple[str, ...]) -> dict[str, str]:
    defects = {}
    for label in labels:
        matches = _label_values(body, label)
        if not (len(matches) == 1 and matches[0]):
            defects[label] = "欠落" if not matches else "重複" if len(matches) > 1 else "空欄"
    return defects


def _single_value(body: str, label: str) -> str | None:
    matches = _label_values(body, label)
    return matches[0] if len(matches) == 1 and matches[0] else None


def _preceding_origin(rows: list[list[str]], row: list[str]) -> int | None:
    if classification(issue_content(row)) != REREGISTERED_CLASSIFICATION:
        return None
    origin = carried_origin(issue_content(row))
    if (
        origin is not None
        and origin <= len(rows)
        and int(_normalized(rows[origin - 1][0])) == int(_normalized(row[0])) - 1
        and rows[origin - 1][1] == row[1]
    ):
        return origin
    return None


def _related_row_matches(rows: list[list[str]], row: list[str], related: str, origin: int | None) -> bool:
    if related == "なし":
        return origin is None
    if _RELATED_ROW_RE.fullmatch(related) is None:
        return False
    preceding_id = int(related.removeprefix("行"))
    if preceding_id > len(rows) or (origin is not None and preceding_id != origin):
        return False
    preceding = rows[preceding_id - 1]
    return (
        int(_normalized(preceding[0])) == int(_normalized(row[0])) - 1
        and preceding[1] == row[1]
        and not preceding[2].strip().startswith(_OWN_RECORD_PREFIX)
    )


def _requires_method_review(related: str | None, disposition: str | None, origin: int | None) -> bool:
    """方式の見直しの5項目が要るか、本文と行から独立に判定できる範囲で返す。  pyfltr: allow-comment

    採否が読めないときは採用の場合に備えて求める。前回から残存の行は前回行が直前ラウンドの元の指摘に決まるため、
    同一論点の前回行の記述によらず求める。
    """
    if disposition not in (None, "採用"):
        return False
    return origin is not None or (related is not None and _RELATED_ROW_RE.fullmatch(related) is not None)


def require_decision(rows: list[list[str]], row_id: int, body: str, *, response_argument: str = "") -> str:
    """採否本文を検査し、採否の値を返す。  pyfltr: allow-comment

    ラベルの欠落・重複・空欄、採否と判定対象の値、同一論点の前回行の照合の不備は、
    独立に判定できるものを1回の拒否にまとめる。不備が値か照合の1件だけのときは、その不備に合う案内で拒否する。
    """
    row = rows[row_id - 1]
    issue = issue_content(row)
    next_action = (
        f"`atk review-table respond <表の絶対パス> --row-id {row_id} --decision-file <採否本文>{response_argument}`で補う。"
        f"記録する値は{_LABEL_DEFINITION}を参照"
    )
    defects = _label_defects(body, DECISION_LABELS)
    disposition = _single_value(body, "採否:")
    related = _single_value(body, RELATED_ROW_LABEL)
    origin = _preceding_origin(rows, row)
    if _requires_method_review(related, disposition if disposition in DISPOSITION_VALUES else None, origin):
        defects |= _label_defects(body, METHOD_REVIEW_LABELS)
    related_mismatch = related is not None and not _related_row_matches(rows, row, related, origin)
    mismatch_reason = "同一論点の前回行が直前ラウンドの指摘を指していない" + (
        f"（前回から残存の元の指摘: 行{origin}）" if origin is not None else ""
    )
    scope = _single_value(body, "判定対象:")
    if disposition is not None and disposition not in DISPOSITION_VALUES:
        defects.setdefault("採否:", f"正規値でない（{'・'.join(DISPOSITION_VALUES)}）")
    if scope is not None and scope not in SCOPE_VALUES:
        defects.setdefault("判定対象:", f"正規値でない（{'・'.join(SCOPE_VALUES)}）")
    if any(reason in ("欠落", "重複", "空欄") for reason in defects.values()) or len(defects) + related_mismatch > 1:
        detail = "、".join(f"{label} {reason}" for label, reason in defects.items())
        if related_mismatch:
            detail += f"。{mismatch_reason}"
        example = "\n入力例: 採否: 採用" if "採否:" in defects else ""
        method = (
            f"\n{'、'.join(METHOD_REVIEW_LABELS)}は、同一論点の前回行が`行<ID>`で採否が採用の時と、前回から残存の指摘を採用する時に必須"
            if any(label in defects for label in METHOD_REVIEW_LABELS)
            else ""
        )
        raise _ActionableError(
            f"{_row_position(row_id)}の採否本文の書式不備: {detail}", next_action=next_action + example + method
        )
    assert disposition is not None and related is not None
    if disposition not in DISPOSITION_VALUES:
        raise _ActionableError(f"{_row_position(row_id)}の採否が正規値ではない", next_action=next_action)
    if scope not in SCOPE_VALUES:
        raise _ActionableError(
            f"{_row_position(row_id)}の判定対象が正規値ではない",
            next_action=next_action + "\n入力例: 判定対象: 通常利用での実害",
        )
    if scope == "元の要件・完成条件の未達" and disposition != "採用":
        raise _ActionableError(f"{_row_position(row_id)}の元の未達は不採用・移管にできない", next_action=next_action)
    added = classification(issue) == "要求追加" or scope == "追加要求"
    if disposition == "採用" and added:
        raise _ActionableError(
            f"{_row_position(row_id)}の要求追加は元の修正に採用できない",
            next_action=f"採否を`移管`か`不採用`にし、{next_action}",
        )
    if disposition == "採用" and scope == "追加改善":
        raise _ActionableError(
            f"{_row_position(row_id)}の追加改善は元の修正に採用できない",
            next_action=(
                "指摘が今回の変更の持ち込んだ誤りなら、レビュー担当の分類を写さず、判定対象を要求の目的と実害から決め直す"
                "（要求の範囲の成果物なら`元の要件・完成条件の未達`、範囲外でも読者やユーザーに実害があれば`通常利用での実害`）。"
                f"そうでなければ採否を`不採用`か`移管`にする。{next_action}"
            ),
        )
    if related_mismatch:
        raise _ActionableError(f"{_row_position(row_id)}の{mismatch_reason}", next_action=next_action)
    return disposition


def response_labels(row: list[str], disposition: str) -> tuple[str, ...]:
    if disposition != "採用":
        return NO_RESPONSE_REASON_LABELS
    labels = RESPONSE_LABELS if requires_acceptance_result(row) else LEGACY_RESPONSE_LABELS
    if requires_acceptance_result(row) and classification(issue_content(row)) == REREGISTERED_CLASSIFICATION:
        labels = (*labels, CAUSE_AXES_LABEL)
    return labels


def response_disposition(row: list[str]) -> str | None:
    state = response_state(row)
    return {"adopted": "採用", "transferred": "移管", "rejected": "不採用"}.get(state)


def undecided_response_rows(rows: list[list[str]]) -> list[int]:
    """応答があり採否がない実行レビューの指摘の行IDを返す。  pyfltr: allow-comment

    recheckが完了へ記録し直して取り下げた前回から残存の行（対応不要理由をCLIが書く）は除く。
    """
    found = []
    for row_id, row in enumerate(rows, start=1):
        if row[1] != "exec-review" or row[2].strip().startswith(_OWN_RECORD_PREFIX) or decision_content(row):
            continue
        if not (row[5].strip() or row[6].strip()):
            continue
        origin = carried_origin(issue_content(row))
        if origin is not None and row[6] == withdrawn_reason(origin, int(_normalized(row[0]))):
            continue
        found.append(row_id)
    return found


_RESPONSE_MARKER = re.compile(r"<!-- review-response-v2:([0-9a-f]{32}) -->")
_RECHECK_SUFFIX = re.compile(r" <!-- review-verdict:([0-9a-f]{64}) -->$")


def _response_version(lines: list[str]) -> tuple[int, str] | None:
    for index in range(len(lines) - 1, -1, -1):
        if marker := _RESPONSE_MARKER.fullmatch(lines[index].strip()):
            return index, marker[1]
    return None


def response_content(body: str) -> str:
    lines = body.split("\n")
    version = _response_version(lines)
    marked = version[0] if version else None
    return "\n".join(line for index, line in enumerate(lines) if index != marked and not line.strip().startswith(RECHECK_LABEL))


def response_with_history(body: str, *previous: str) -> str:
    version = f"<!-- review-response-v2:{uuid.uuid4().hex} -->"
    return "\n".join([body, version, *(line for cell in previous for line in recheck_lines(cell))])


def bind_recheck(line: str, row_id: int, body: str) -> str:
    version = _response_version(body.splitlines())
    identity = json.dumps([row_id, version[1] if version else None, response_content(body), line], ensure_ascii=False)
    return f"{line} <!-- review-verdict:{hashlib.sha256(identity.encode()).hexdigest()} -->"


def recheck_entries(body: str, row_id: int) -> list[tuple[int, str, int | None]]:
    entries: list[tuple[int, str, int | None]] = []
    lines = body.splitlines()
    version = _response_version(lines)
    for line in lines:
        line = line.strip()
        if receipt := _RECHECK_SUFFIX.search(line):
            candidate = line[: receipt.start()]
            if bind_recheck(candidate, row_id, body) != line:
                continue
        elif version is not None:
            continue
        else:
            candidate = line
        matched = _RECHECK_LINE_RE.fullmatch(candidate)
        if matched is not None:
            if matched.group(2):
                entries.append((int(matched.group(1)), matched.group(2), None))
            else:
                entries.append((int(matched.group(1)), matched.group(3), int(matched.group(4))))
    return entries


def carried_origin(issue: str) -> int | None:
    origins = [matched.group(1) for line in issue.splitlines() if (matched := _ORIGIN_LINE_RE.fullmatch(line.strip()))]
    return int(origins[0]) if len(origins) == 1 else None


def _is_carried_row(rows: list[list[str]], row_id: int, origin_row_id: int, round_value: int, track: str) -> bool:
    if not 1 <= row_id <= len(rows):
        return False
    row = rows[row_id - 1]
    return (
        _normalized(row[0]) == str(round_value)
        and _normalize_track(row[1]) == _normalize_track(track)
        and not row[2].strip().startswith(_OWN_RECORD_PREFIX)
        and classification(row[3]) == REREGISTERED_CLASSIFICATION
        and carried_origin(row[3]) == origin_row_id
    )


def _valid_verdicts(rows: list[list[str]], row_id: int) -> list[tuple[int, str, int | None]]:
    row = rows[row_id - 1]
    row_round = int(_normalized(row[0]))
    return [
        entry
        for cell in (row[5], row[6])
        for entry in recheck_entries(cell, row_id)
        if entry[0] > row_round
        and (entry[1] == RECHECK_DONE or (entry[2] is not None and _is_carried_row(rows, entry[2], row_id, entry[0], row[1])))
    ]


def display_row(rows: list[list[str]], row_id: int) -> list[str]:
    row = rows[row_id - 1].copy()
    row[3] = issue_content(row)
    valid = set(_valid_verdicts(rows, row_id))
    for column in (5, 6):
        lines = [response_content(row[column])]
        lines.extend(
            f"{RECHECK_LABEL} ラウンド{round_value} {verdict}" + (f" 行{carried_id}" if carried_id is not None else "")
            for round_value, verdict, carried_id in recheck_entries(row[column], row_id)
            if (round_value, verdict, carried_id) in valid
        )
        row[column] = "\n".join(lines)
    return row


def uses_versioned_response(row: list[str]) -> bool:
    return any(
        _response_version(cell.splitlines()) is not None or any(_RECHECK_SUFFIX.search(line) for line in cell.splitlines())
        for cell in row[5:7]
    )


def require_carried_issue(issue: str, option: str, *, track: str) -> None:
    _require_labels(issue, _issue_labels(track), option, _ISSUE_LABEL_DEFINITION)
    if any(line.strip().startswith((CLASSIFICATION_LABEL, ORIGIN_LABEL)) for line in issue.splitlines()):
        raise _ActionableError(
            f"{option}の本文に{CLASSIFICATION_LABEL}か{ORIGIN_LABEL}で始まる行がある",
            next_action="区分と元の指摘の行はrecheckが書くため、その行を除いて同じコマンドを再実行する",
        )
    _require_issue_description(issue, option, track=track)


def carried_issue(issue: str, origin_row_id: int) -> str:
    return f"{CLASSIFICATION_LABEL} {REREGISTERED_CLASSIFICATION}\n{ORIGIN_LABEL} 行{origin_row_id}\n{issue}"


def withdrawn_reason(origin_row_id: int, round_value: int) -> str:
    return f"根拠の所在: 行{origin_row_id}のラウンド{round_value}の再確認を完了へ記録し直した\n判断主体: レビュー担当"


def recheck_lines(body: str) -> list[str]:
    return [line.strip() for line in body.splitlines() if line.strip().startswith(RECHECK_LABEL)]


def reject_recheck_label(body: str, option: str) -> None:
    if any(line.strip().startswith(RECHECK_LABEL) for line in body.splitlines()):
        raise _ActionableError(
            f"{option}の本文に{RECHECK_LABEL}で始まる行がある",
            next_action=(
                f"{RECHECK_LABEL}はレビュー担当が`atk review-table recheck`で記録する判定に使うため、"
                "その行を除くか行頭の語を変えて同じコマンドを再実行する"
            ),
        )

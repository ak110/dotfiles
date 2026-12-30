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
DECISION_MAKER_VALUES = ("メイン", "レーン担当", "統括", "ユーザー", "レビュー担当")
_TRANSFER_TARGET_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
CLASSIFICATION_LABEL = "区分:"
CLASSIFICATION_VALUES = ("前回から残存", "修正に起因", "前回の見落とし", "新しい変更", "要求追加")
_OWN_RECORD_PREFIX = "担当の記録:"
# 登録先の行をレビュー担当に選ばせると、別の指摘の行を指しても収束と判定できたため、登録はこのCLIだけが行い、登録した行
# へ元の指摘の識別子（`元の指摘: 行<row-id>`）を書く。 pyfltr: allow-comment(判断の理由)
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
    return _TRACK_ALIASES.get(value, value)


def _drop_legacy_response_needed(row: list[str]) -> list[str]:
    if len(row) == _LEGACY_WIDE_COLUMN_COUNT:
        return [*row[:5], *row[6:]]
    fifth = _normalized(row[4]).casefold()
    if fifth in _YES_VALUES or fifth in _NO_VALUES:
        return [*row[:4], "", *row[5:]]
    return row


def _decode_text(text: str) -> list[tuple[str, list[str]]]:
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
    rows = [row for _raw_line, row in _decode_text(text)]
    return [display_row(rows, row_id) for row_id in range(1, len(rows) + 1)]


def _label_values(body: str, label: str) -> list[str]:
    return [line.strip()[len(label) :].strip() for line in body.splitlines() if line.strip().startswith(label)]


def response_state(row: list[str]) -> str:
    if row[5].strip():
        return "adopted"
    if not row[6].strip():
        return "unanswered"
    if (decision := parse_decision(decision_content(row))) is not None:
        return "transferred" if decision == "移管" else "rejected"
    targets = _label_values(row[6], "移管先:")
    return "transferred" if len(targets) == 1 and _TRANSFER_TARGET_RE.fullmatch(targets[0]) else "rejected"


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


def _validate_rows(rows: list[list[str]], *, require_responses: bool = False) -> None:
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


def _require_issue_text(issue: str, option: str) -> None:
    if not issue.strip():
        raise _ActionableError(f"{option}の本文が空である", next_action="指摘内容を記入して再実行する")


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


DISPOSITION_LABEL = "採否:"
DISPOSITION_VALUES = ("採用", "不採用", "移管")


_DECISION_LINE = re.compile(
    rf"[\s>*_`-]*(?:{DISPOSITION_LABEL[:-1]}[*_`]*\s*[:：][\s*_`]*({'|'.join(DISPOSITION_VALUES)})(?:する|とする|した)?"
    rf"(?:$|[\s。、,.（(*_`])|({'|'.join(DISPOSITION_VALUES)})[\s。*_`]*$)"
)


def parse_decision(body: str) -> str | None:
    found = {match[1] or match[2] for line in body.splitlines() if (match := _DECISION_LINE.match(line))}
    return found.pop() if len(found) == 1 else None


def decision_body(disposition: str, reason: str) -> str:
    if parse_decision(reason) == disposition:
        return reason
    return f"{DISPOSITION_LABEL} {disposition}\n{reason}".strip()


def require_decision(row_id: int, body: str) -> str:
    disposition = parse_decision(body)
    if disposition is None:
        raise _ActionableError(
            f"{_row_position(row_id)}の採否を1つに決められない",
            next_action=f"値を`--decision`で{'・'.join(DISPOSITION_VALUES)}から指定する。理由は--decision-fileへ自由に書ける",
        )
    return disposition


def matches_response(disposition: str, *, adopted: bool) -> bool:
    return (disposition == "採用") == adopted


_RESPONSE_MARKER = re.compile(r"<!-- review-response-v2:([0-9a-f]{32}) -->")
_RECHECK_SUFFIX = re.compile(r" <!-- review-verdict:([0-9a-f]{64}) -->$")


def _response_version(lines: list[str]) -> tuple[int, str] | None:
    for index in range(len(lines) - 1, -1, -1):
        if marker := _RESPONSE_MARKER.fullmatch(lines[index].strip()):
            return index, marker[1]
    return None


def response_content(body: str) -> str:
    lines = body.split("\n")
    if version := _response_version(lines):
        return "\n".join(lines[: version[0]])
    return "\n".join(line for line in lines if not line.strip().startswith(RECHECK_LABEL))


def response_with_history(body: str, *previous: str) -> str:
    version = f"<!-- review-response-v2:{uuid.uuid4().hex} -->"
    return "\n".join([body, version, *(line for cell in previous for line in recheck_lines(cell))])


def bind_recheck(line: str, row_id: int, body: str) -> str:
    version = _response_version(body.splitlines())
    identity = json.dumps([row_id, version[1] if version else None, response_content(body), line], ensure_ascii=False)
    return f"{line} <!-- review-verdict:{hashlib.sha256(identity.encode()).hexdigest()} -->"


def recheck_entries(body: str, row_id: int) -> list[tuple[int, str, int | None]]:
    versioned = _response_version(body.splitlines()) is not None
    entries: list[tuple[int, str, int | None]] = []
    for raw in body.splitlines():
        line = raw.strip()
        receipt = _RECHECK_SUFFIX.search(line)
        candidate = line[: receipt.start()] if receipt else line
        if versioned and line != bind_recheck(candidate, row_id, body):
            continue
        if not versioned and receipt is not None and line != bind_recheck(candidate, row_id, body):
            continue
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


def carried_issue(issue: str, origin_row_id: int) -> str:
    labels = {CLASSIFICATION_LABEL: REREGISTERED_CLASSIFICATION, ORIGIN_LABEL: f"行{origin_row_id}"}
    body = []
    for line in issue.splitlines(keepends=True):
        name, separator, value = line.strip().partition(":")
        label = name + separator
        if label not in labels:
            body.append(line)
        elif value.strip() != labels[label]:
            raise _ActionableError(
                f"再確認の引き継ぎ行では「{label} {labels[label]}」を使う",
                next_action=f"--issue-fileから「{label}」の行を外し、残る問題を書いて再実行する",
            )
    remaining = "".join(body)
    _require_issue_text(remaining, "--issue-fileの残る問題")
    return "".join(f"{key} {value}\n" for key, value in labels.items()) + remaining


def withdrawn_reason(origin_row_id: int, round_value: int) -> str:
    return f"根拠の所在: 行{origin_row_id}のラウンド{round_value}の再確認を完了へ記録し直した\n判断主体: レビュー担当"


def recheck_lines(body: str) -> list[str]:
    lines = body.splitlines()
    if version := _response_version(lines):
        lines = lines[version[0] + 1 :]
    return [line.strip() for line in lines if line.strip().startswith(RECHECK_LABEL)]

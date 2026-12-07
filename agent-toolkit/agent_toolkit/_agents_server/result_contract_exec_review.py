from __future__ import annotations

import json
import pathlib

from agent_toolkit._agents_server.result_projection import visible_result_lines

_REVIEW_HEAD = "レビューHEAD:"
_ORIGINAL = "正式原本:"
_READER = "読者別探索:"
_RECURRENCE = "再発防止観点:"
_RECURRENCE_VALUES = ("確認済み", "該当文書なし")
_NO_DOCUMENTS = "文章成果物なし"


def exec_review_reason(message: str) -> str | None:
    lines = _lines(message)
    original = _value(lines, _ORIGINAL)
    if original is not None and _value(lines, _REVIEW_HEAD) is None:
        try:
            lines = _lines(pathlib.Path(original).read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, ValueError:
            return None
    if _value(lines, _REVIEW_HEAD) is None:
        return None
    missing: list[str] = []
    reader = _value(lines, _READER)
    if reader is None or not _reader_done(reader):
        missing.append("読者別探索（各対象に`sessions`・`direct`・`omission`のどれか、または`文章成果物なし`）")
    recurrence = _value(lines, _RECURRENCE)
    if recurrence is None or not _recurrence_done(recurrence):
        missing.append("再発防止観点の確認（`確認済み（<走査記録の所在>）`か`該当文書なし（<検索と終了コード>）`）")
    if not missing:
        return None
    return (
        "実行レビューの返却に、行った観点の申告がありません: "
        + "、".join(missing)
        + "。観点を行って申告を直すか、担当の中で行えなければ続行できない区分と理由の2行で返してください"
    )


def _lines(text: str) -> list[str]:
    return [line.strip().removeprefix("- ") for line in visible_result_lines(text)]


def _value(lines: list[str], prefix: str) -> str | None:
    for line in lines:
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip()
    return None


def _recurrence_done(value: str) -> bool:
    for head in _RECURRENCE_VALUES:
        if value.startswith(head):
            detail = value.removeprefix(head).strip(" 　（）()")
            return bool(detail)
    return False


def _reader_done(value: str) -> bool:
    if value == _NO_DOCUMENTS:
        return True
    try:
        declared, _ = json.JSONDecoder().raw_decode(value)
    except ValueError:
        return False
    if not isinstance(declared, dict):
        return False
    targets = [
        target
        for group in ("files", "external")
        if isinstance(declared.get(group), dict)
        for target in declared[group].values()
    ]
    return bool(targets) and all(_target_done(target) for target in targets)


def _target_done(target: object) -> bool:
    if not isinstance(target, dict):
        return False
    sessions = target.get("sessions")
    direct = target.get("direct")
    omission = target.get("omission")
    return (
        (isinstance(sessions, list) and bool(sessions))
        or (isinstance(direct, list) and bool(direct))
        or (isinstance(omission, str) and bool(omission.strip()))
    )

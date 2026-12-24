from __future__ import annotations

import collections
import re
from typing import Any

from agent_toolkit._common import runtime_inserted as _runtime_inserted
from session_evidence_extract import _CollectedRecord
from session_evidence_wait import wait_result_events

_RETURN_STATUS_PREFIXES = ("状態:", "status:")


_ESCALATION_REASON_PREFIX = "続行できない理由:"


_NO_ESCALATION_REASONS = frozenset({"", "なし"})


_ESCALATION_RETURN_STATUS = "needs_escalation"


_COMPLETED_RETURN_LINES = frozenset(f"{prefix} completed" for prefix in _RETURN_STATUS_PREFIXES)


_UNRESOLVED_RETURN_PREFIXES = ("未解決の指摘数:", "unresolved:")


_ESCALATION_REASON_PREFIXES = (_ESCALATION_REASON_PREFIX, "reason:")


_DELEGATE_COMPLETION_VALUES = frozenset(
    {
        "計画作成完了",
        "計画なし準備完了",
        "計画検査完了",
        "実装完了",
        "対応完了",
        "対応完了（再レビュー不要）",
        "統合完了",
        "公開完了",
    }
)


_UNEXPECTED_EVENT_PREFIXES = ("想定外事象:", "想定外事象：")


_VERDICT_LINE = re.compile(r"^(?:#+\s*)?(?:\*\*)?\s*判定[^:：]{0,30}[:：]\s*(?:\*\*)?\s*(?P<value>\S.*)$")


_SHELL_DELEGATION_MARKER = "次のコマンドを実行し、結果を報告せよ。"


_REPORTED_EXIT_CODE = re.compile(r"(?:終了コード|exit(?:[_ ]?code)?|(?<![A-Za-z])rc)[^0-9\n]{0,15}?(\d+)", re.IGNORECASE)


_REPORTED_NONZERO_COUNT = re.compile(
    r"(?:(?:failed|warnings?|diagnostics)[\"'`]*\s*[:=]\s*[1-9])|(?:(?:失敗|警告|診断)[^0-9\n]{0,10}?[1-9][0-9]*\s*件)",
    re.IGNORECASE,
)


def _delegate_notice_events(collected: list[_CollectedRecord]) -> list[dict[str, Any]]:
    events = []
    for item in collected:
        for event, bodies in wait_result_events(item.records):
            lines = [line for body in bodies for line in _runtime_inserted.reported_improvement_lines(body)]
            if lines:
                events.append({**event, "record": item.record_id, "text": "\n".join(dict.fromkeys(lines))})
    return events


def _is_delegate_return(event: dict[str, Any], *, main_record_id: str = "main") -> bool:
    if event.get("kind") != "final-result" or event.get("record") == main_record_id:
        return False
    text = event.get("text")
    return isinstance(text, str) and bool(text.strip()) and not _is_escalation_return(event)


def _is_escalation_return(event: dict[str, Any]) -> bool:
    if event.get("kind") != "final-result":
        return False
    text = event.get("text")
    if not isinstance(text, str):
        return False
    lines = [line.strip() for line in text.splitlines()]
    if any(
        line.startswith(_ESCALATION_REASON_PREFIX)
        and line.removeprefix(_ESCALATION_REASON_PREFIX).strip() not in _NO_ESCALATION_REASONS
        for line in lines
    ):
        return True
    return any(
        line.removeprefix(prefix).strip() == _ESCALATION_RETURN_STATUS
        for line in lines
        for prefix in _RETURN_STATUS_PREFIXES
        if line.startswith(prefix)
    )


def _is_normal_delegate_return(event: dict[str, Any], *, shell: bool = False, resumed: bool = False) -> bool:
    """`状態: completed`の前に置いた前置きの文は、1回の配送で終えた委譲先に限って正常な完了に含める。
    再開された委譲先（`resumed`）の前置きは、受け取り済みの報告の返し直しのような異常を述べる場合があるためである。
    pyfltr: allow-comment(判断の理由)
    """
    text = event.get("text")
    if not isinstance(text, str):
        return False
    if _runtime_inserted.reported_improvement_lines(text):
        return False
    lines = [line.strip() for line in text.splitlines()]
    if any(line.startswith(_UNEXPECTED_EVENT_PREFIXES) for line in lines):
        return False
    body = [line for line in lines if line and not line.startswith("```")]
    if not body:
        return False
    if body[0] in _COMPLETED_RETURN_LINES or (not _COMPLETED_RETURN_LINES.isdisjoint(body) and not resumed):
        unresolved = [line.partition(":")[2].strip() for line in body if line.startswith(_UNRESOLVED_RETURN_PREFIXES)]
        return all(value == "0" for value in unresolved)
    if body[0] in _DELEGATE_COMPLETION_VALUES:
        return True
    if shell:
        exit_codes = [int(match.group(1)) for match in _REPORTED_EXIT_CODE.finditer(text)]
        return bool(exit_codes) and all(code == 0 for code in exit_codes) and not _REPORTED_NONZERO_COUNT.search(text)
    verdicts = [match.group("value") for line in body if (match := _VERDICT_LINE.match(line)) is not None]
    if not verdicts or "不適合" in text or "不合格" in text:
        return False
    return all(value.startswith(("適合", "合格")) for value in verdicts)


def _delegation_record_kinds(timeline: list[dict[str, Any]], *, main_record_id: str = "main") -> tuple[set[str], set[str]]:
    user_texts: dict[str, list[str]] = collections.defaultdict(list)
    for event in timeline:
        record, text = event.get("record"), event.get("text")
        if (
            event.get("kind") == "user"
            and isinstance(record, str)
            and record != main_record_id
            and isinstance(text, str)
            and not event.get("runtime_inserted")
            and not text.startswith("# AGENTS.md instructions")
        ):
            user_texts[record].append(text)
    shell = {record for record, texts in user_texts.items() if texts and _SHELL_DELEGATION_MARKER in texts[0]}
    resumed = {record for record, texts in user_texts.items() if len(texts) >= 2}
    return shell, resumed

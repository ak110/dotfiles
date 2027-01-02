"""担当のDBに残る改善の調査の返却を、短い一覧と詳細で照会する。

終わった調査の記録を`lane_reason`へ書き写すと消し忘れが溜まり読み書きの費用が増えるため、
30日保持される担当のDBの返却をそのまま引く（`20270101-212130-733.md`）。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import itertools
import json
import pathlib
import re
import time
from typing import Any, NamedTuple

from agent_toolkit._common import agents_db_storage, display_time, task_documents

_LEGACY_SURVEY_SINCE = datetime.datetime(2026, 12, 26, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=9))).timestamp()
"""役割`improvement-survey`を導入する前に、役割を指定せず起動した調査を対象にする開始時刻。 pyfltr: allow-comment(判断の理由)"""

_REPEAT_AFTER_SECONDS = 2 * 3600
"""0件の後に同じ題材を調べ直すまでの時間。2026年12月26日〜2027年1月2日の調査1,053件では、0件の返却から2時間以内に始めた
調べ直し（111件）で起票があったのは約5%、2時間より後（57件）では約14%、初めての題材では約20%だった。
pyfltr: allow-comment(判断の理由)
"""

_SURVEY_LABEL = re.compile(r"(?:^survey[-_]|survey|調査)", re.IGNORECASE)
_TOPIC_PREFIX = re.compile(r"^(?:surplus-)?survey\d*[-_]+", re.IGNORECASE)
_TOPIC_SUFFIX = re.compile(r"(?:[-_]?\d++|[-_][a-z])+$", re.IGNORECASE)
_FIELD_CREATED = re.compile(r"^起票・追記したWI[:：]\s*(.+)$", re.MULTILINE)
_FIELD_SCOPE = re.compile(r"^読んだ範囲と基点[:：]\s*(.+)$", re.MULTILINE)
_FIELD_REMAINING = re.compile(r"^読み残し[:：]\s*(.+)$", re.MULTILINE)


class SurveyRecord(NamedTuple):
    session_id: str
    topic: str
    label: str
    repo: str
    cwd: str
    ended_at: float
    created_wis: str
    remaining: str
    message: str


def normalize_topic(label: str, cwd: str, session_id: str) -> str:
    """表示名から末尾の時刻や連番を外し、同じ題材の調査を1つにまとめる。 pyfltr: allow-comment(判断の理由)"""
    raw = label.strip()
    if raw:
        stripped = _TOPIC_PREFIX.sub("", raw)
        stripped = _TOPIC_SUFFIX.sub("", stripped).strip("-_")
        if stripped:
            return stripped
        return raw
    if cwd:
        return pathlib.Path(cwd).name or session_id[:12]
    return session_id[:12]


def _is_survey_row(task_role: str | None, label: str, created_at: float, message: str) -> bool:
    if task_role:
        role = pathlib.Path(task_role.strip()).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
        return role == "improvement-survey"
    if created_at < _LEGACY_SURVEY_SINCE:
        return False
    return bool(_SURVEY_LABEL.search(label)) or _FIELD_SCOPE.search(message) is not None


def _short_created(message: str) -> str:
    match = _FIELD_CREATED.search(message)
    if match is None:
        return "不明"
    value = match.group(1).strip()
    return "0件" if value.startswith("0件") or value == "なし" else "あり"


def _short_remaining(message: str) -> str:
    match = _FIELD_REMAINING.search(message)
    if match is None:
        return "不明"
    value = match.group(1).strip()
    return "なし" if value in {"なし", "なし。", "無し", "無し。"} or value.startswith("なし（") else "あり"


def _timestamp(value: object) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.datetime.fromisoformat(value).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def collect(*, state_root: pathlib.Path | None = None) -> list[SurveyRecord]:
    """担当のDBから完了した改善の調査の返却を新しい順に返す。 pyfltr: allow-comment(判断の理由)"""
    if not agents_db_storage.exists(state_root):
        return []
    query = (
        "SELECT a.id, a.created_at, a.updated_at, a.row, m.body AS result_body, m.created_at AS result_at "
        "FROM agents a "
        "JOIN messages m ON m.id = ("
        "  SELECT m2.id FROM messages m2 WHERE m2.agent_id = a.id AND m2.kind = 'result' ORDER BY m2.id DESC LIMIT 1"
        ")"
    )
    records: list[SurveyRecord] = []
    with agents_db_storage.connect(state_root) as connection:
        rows = connection.execute(query).fetchall()
    for row in rows:
        created_at = _timestamp(row["created_at"])
        try:
            agent_data: dict[str, Any] = json.loads(row["row"])
            result_data: dict[str, Any] = json.loads(row["result_body"])
        except ValueError:
            continue
        message = str(result_data.get("agent_message") or "").strip()
        if not message:
            continue
        task_role = agent_data.get("task_role")
        label = str(agent_data.get("label") or "")
        if not _is_survey_row(task_role if isinstance(task_role, str) else None, label, created_at, message):
            continue
        cwd = str(agent_data.get("cwd") or "")
        repo = pathlib.Path(cwd).name if cwd else "-"
        ended_at = _timestamp(row["result_at"]) or _timestamp(row["updated_at"]) or created_at
        records.append(
            SurveyRecord(
                session_id=str(row["id"]),
                topic=normalize_topic(label, cwd, str(row["id"])),
                label=label or "-",
                repo=repo,
                cwd=cwd,
                ended_at=ended_at,
                created_wis=_short_created(message),
                remaining=_short_remaining(message),
                message=message,
            )
        )
    records.sort(key=lambda item: item.ended_at, reverse=True)
    return records


def _match_rank(record: SurveyRecord, query: str) -> int | None:
    """一致の強さを返す（0が最も強い）。題材・表示名の一致を本文のみの一致より先に並べる。
    pyfltr: allow-comment(判断の理由)
    """
    needle = query.strip().lower()
    if not needle:
        return 0
    tokens = needle.split()
    topic_lower = record.topic.lower()
    label_lower = record.label.lower()
    session_lower = record.session_id.lower()
    if session_lower == needle or session_lower.startswith(needle) or topic_lower == needle or label_lower == needle:
        return 0
    name_space = f"{topic_lower}\n{label_lower}"
    if all(token in name_space for token in tokens):
        return 1
    meta_space = f"{name_space}\n{record.repo.lower()}\n{record.cwd.lower()}"
    if all(token in meta_space for token in tokens):
        return 2
    full_space = f"{meta_space}\n{record.message.lower()}"
    if all(token in full_space for token in tokens):
        return 3
    return None


def _matched(records: list[SurveyRecord], query: str) -> list[SurveyRecord]:
    ranked = [(rank, record) for record in records if (rank := _match_rank(record, query)) is not None]
    ranked.sort(key=lambda item: (item[0], -item[1].ended_at))
    return [record for _, record in ranked]


def format_summary(
    *,
    query: str | None = None,
    limit: int = 60,
    state_root: pathlib.Path | None = None,
    now: float | None = None,
) -> str:
    current = time.time() if now is None else now
    records = collect(state_root=state_root)
    grouped: dict[tuple[str, str], list[SurveyRecord]] = {}
    for record in records:
        grouped.setdefault((record.topic, record.repo), []).append(record)
    if query:
        grouped = {(record.topic, record.repo): grouped[record.topic, record.repo] for record in _matched(records, query)}
    if not grouped:
        return "該当する調査の返却はない。"
    lines = ["主題 | リポジトリ | 最終返却 | 起票 | 読み残し | 回数 | 続けて0件 | 次の調査"]
    shown = list(grouped.values())[: max(limit, 1)]
    for items in shown:
        latest = items[0]
        misses = len(list(itertools.takewhile(lambda item: item.created_wis == "0件", items)))
        again = latest.ended_at + _REPEAT_AFTER_SECONDS
        following = f"{display_time.format_display_time(again)}以降" if misses and current < again else "可"
        stamp = display_time.format_display_time(latest.ended_at)
        lines.append(
            f"{latest.topic} | {latest.repo} | {stamp} | {latest.created_wis} | {latest.remaining} | {len(items)}回"
            f" | {misses}回 | {following}"
        )
    if len(grouped) > len(shown):
        lines.append(f"（ほか{len(grouped) - len(shown)}主題。--query <語> か --limit で絞る）")
    return "\n".join(lines)


def format_details(
    query: str,
    *,
    limit: int = 5,
    state_root: pathlib.Path | None = None,
) -> str:
    records = _matched(collect(state_root=state_root), query)
    if not records:
        return f"「{query}」に一致する調査の返却はない。"
    shown = records[: max(limit, 1)]
    blocks = []
    for record in shown:
        stamp = display_time.format_display_time(record.ended_at)
        header = f"## {record.topic}（{record.repo} / {record.label} / {record.session_id} / {stamp}）"
        blocks.append(f"{header}\n{record.message}")
    if len(records) > len(shown):
        blocks.append(f"（ほか{len(records) - len(shown)}件。--limit で件数を増やせる）")
    return "\n\n".join(blocks)

"""`atk agents wait`が、runnerで動く担当の結果と通知をDBから受け取る処理。  pyfltr: allow-comment

受け取りの印は出力の後に付ける。出力の後・印の前に止まった時だけ、次の待機が同じ行を再び案内する。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import steward, wait_journal, wait_output, wait_status
from agent_toolkit._common import agents_db

type ResultRow = Callable[[str, dict[str, Any], list[dict[str, str]]], dict[str, Any] | int]
type Record = Callable[[list[tuple[list[str], dict[str, Any]]]], None]
"""出力した行を、鍵と共に待機記録へ残す。process-loopのスーパーバイザーが担当の終わりをここから読む。  pyfltr: allow-comment"""


class _Announced:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __contains__(self, key: object) -> bool:
        return agents_db.setting(self._connection, f"announced:{key}") is not None


def targets(root: str, writer: str, recipient: str | None, state_root: Any = None, *, parent: str | None = None) -> list[str]:
    found = agents_db.receivable(root, writer, recipient, state_root, parent=parent)
    return [agent_id for agent_id, awaited in found.items() if awaited]


def collect(agent_ids: list[str], result_row: ResultRow, record: Record, state_root: Any = None) -> int | None:
    if not agent_ids:
        return 0
    steward.ensure_for_open_agents()
    with agents_db.connect(state_root) as connection:
        rows: list[dict[str, Any]] = []
        keys: list[list[str]] = []
        consumed: list[int] = []
        announced: list[str] = []
        for agent_id in agent_ids:
            current = agents_db.read(agent_id, state_root) or {}
            reports = agents_db.pending_reports(connection, [agent_id])
            notices = [
                {**json.loads(report["body"]), "notice_id": f"db-{report['id']}"}
                for report in reports
                if report["kind"] == "notice"
            ]
            results = [json.loads(report["body"]) for report in reports if report["kind"] == "result"]
            notice_keys = [wait_status.notice_key(agent_id, notice) for notice in notices]
            for index, result in enumerate(results):
                row = result_row(agent_id, result, notices if index == 0 else [])
                if isinstance(row, int):
                    return None
                rows.append(row)
                end = wait_journal.end_key(agent_id, (result["turn_seq"], result["finalized_at"]))
                keys.append([end, *(notice_keys if index == 0 else ())])
            if not results and (row := _waiting_row(connection, agent_id, current, notices, announced)) is not None:
                rows.append(row)
                keys.append(notice_keys if notices else announced[-1:])
            consumed.extend(report["id"] for report in reports)
        if rows:
            wait_output.print_rows(rows)
            record(list(zip(keys, rows, strict=True)))
            agents_db.consume(connection, consumed)
            for key in announced:
                agents_db.set_setting(connection, f"announced:{key}", agents_db.now())
        return len(rows)


def _waiting_row(
    connection: sqlite3.Connection,
    agent_id: str,
    current: Mapping[str, Any],
    notices: list[dict[str, str]],
    announced: list[str],
) -> dict[str, Any] | None:
    response: dict[str, Any] = {
        "session_id": agent_id,
        "status": current.get("status", "running"),
        "label": current.get("label", ""),
    }
    seen: Any = _Announced(connection)
    if notices:
        return {**response, "notices": notices, "next_action": wait_output.notice_next_action(response["label"])}
    if (held := wait_status.unnotified_usage_limit(cast(wait_status.SessionRecord, current), seen)) is not None:
        announced.append(held["key"])
        return {
            **response,
            "usage_limit": {"limit_type": held["limit_type"], "resets_at": held["resets_at"]},
            "next_action": wait_output.usage_limit_next_action(held["limit_type"], held["resets_at"]),
        }
    return None

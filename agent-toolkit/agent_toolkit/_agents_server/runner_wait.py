from __future__ import annotations

import json
import pathlib
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import steward, wait_journal, wait_output, wait_status
from agent_toolkit._common import agents_db

type ResultRow = Callable[[str, dict[str, Any], list[dict[str, str]]], dict[str, Any] | int]
type Record = Callable[[list[tuple[list[str], dict[str, Any]]]], None]


class _Announced:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __contains__(self, key: object) -> bool:
        return agents_db.setting(self._connection, f"announced:{key}") is not None


def targets(root: str, writer: str, recipient: str | None, state_root: Any = None, *, parent: str | None = None) -> list[str]:
    return agents_db.awaited_agents(root, writer, recipient, state_root, parent=parent)


def collect(
    agent_ids: list[str], result_row: ResultRow, record: Record, state_root: Any = None, receipt: pathlib.Path | None = None
) -> int | None:
    """`receipt`は、出力を受け取った側が`receive`へ渡すまで結果を未受領のまま残すために使う。
    pyfltr: allow-comment(連動先)
    """
    if not agent_ids:
        return 0
    with agents_db.connect(state_root) as connection:
        steward.ensure_for_open_agents(connection)
        rows: list[dict[str, Any]] = []
        keys: list[list[str]] = []
        consumed: list[int] = []
        announced: list[str] = []
        with agents_db.snapshot(connection):
            for agent_id in agent_ids:
                selected = agents_db.agent(connection, agent_id)
                current = agents_db.public_row(connection, selected) if selected is not None else {}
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
            if receipt is None:
                _receive(connection, consumed, announced)
            else:
                receipt.write_text(json.dumps([consumed, announced]), encoding="utf-8")
        return len(rows)


def receive(receipt: pathlib.Path) -> None:
    if receipt.exists():
        with agents_db.connect() as connection:
            _receive(connection, *json.loads(receipt.read_text(encoding="utf-8")))


def _receive(connection: sqlite3.Connection, consumed: list[int], announced: list[str]) -> None:
    agents_db.consume(connection, consumed)
    for key in announced:
        agents_db.set_setting(connection, f"announced:{key}", agents_db.now())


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

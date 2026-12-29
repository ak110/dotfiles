from __future__ import annotations

import contextlib
import dataclasses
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
    with contextlib.ExitStack() as locks, agents_db.connect(state_root) as connection:
        steward.ensure_for_open_agents(connection)
        available = [agent for agent in agent_ids if reserve(locks, agent, state_root)]
        batch = prepare(connection, available, result_row)
        if batch is None:
            return None
        if batch.rows:
            wait_output.print_rows(batch.rows)
            record(batch.items())
            if receipt is None:
                _receive(connection, batch.consumed, batch.announced)
            else:
                receipt.write_text(json.dumps([batch.consumed, batch.announced]), encoding="utf-8")
        return len(batch.rows)


def reserve(locks: contextlib.ExitStack, agent: str, state_root: pathlib.Path | None = None) -> bool:
    return locks.enter_context(agents_db.hold(f"report-{agent}", state_root)) is not None


@dataclasses.dataclass
class Batch:
    rows: list[dict[str, Any]]
    keys: list[list[str]]
    consumed: list[int]
    announced: list[str]

    def items(self) -> list[tuple[list[str], dict[str, Any]]]:
        return list(zip(self.keys, self.rows, strict=True))


def prepare(
    connection: sqlite3.Connection, agent_ids: list[str], result_row: ResultRow, *, parent: str | None = None
) -> Batch | None:
    rows: list[dict[str, Any]] = []
    keys: list[list[str]] = []
    consumed: list[int] = []
    announced: list[str] = []
    with agents_db.snapshot(connection):
        owned = {row["id"] for row in agents_db.children(connection, parent, unsettled=True)} if parent is not None else set()
        for agent_id in agent_ids:
            if parent is not None and agent_id not in owned:
                continue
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
            if (
                not results
                and (parent is None or notices)
                and (row := _waiting_row(connection, agent_id, current, notices, announced)) is not None
            ):
                rows.append(row)
                keys.append(notice_keys if notices else announced[-1:])
            consumed.extend(report["id"] for report in reports)
    return Batch(rows, keys, consumed, announced)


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
    record = cast(wait_status.SessionRecord, current)
    if (retry := wait_status.unnotified_api_retry(record, seen)) is not None:
        first_at, seconds = retry
        announced.append(wait_status.api_retry_key(agent_id, first_at))
        return {**response, "next_action": wait_output.api_retry_next_action(seconds)}
    if (held := wait_status.unnotified_usage_limit(record, seen)) is not None:
        announced.append(held["key"])
        return {
            **response,
            "usage_limit": {"limit_type": held["limit_type"], "resets_at": held["resets_at"]},
            "next_action": wait_output.usage_limit_next_action(held["limit_type"], held["resets_at"]),
        }
    return None

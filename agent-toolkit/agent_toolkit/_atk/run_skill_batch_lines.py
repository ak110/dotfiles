from __future__ import annotations

import datetime
import json
import pathlib
import re
import sqlite3
from collections.abc import Iterable, Iterator
from typing import Any

from agent_toolkit._agents_server import launch_requests
from agent_toolkit._atk.loop import supervisor_inbox
from agent_toolkit._atk.wi import layout
from agent_toolkit._common import (
    agents_db,
    agy_records,
    private_notes,
    runtime_inserted,
    session_record_data,
    session_record_paths,
    session_review,
    session_review_lines,
    state_paths,
)

_SINCE = datetime.datetime(2026, 12, 16, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
_BACKLOG_LIMIT = 200
_COLLECT_INTERVAL = 6 * 60 * 60
_MATCH_LENGTH = 15
_NEEDLES = tuple(
    form
    for marker in (runtime_inserted.IMPROVEMENT_MARKER, runtime_inserted.REFLECTION_CANDIDATE_MARKER)
    for form in (marker.encode(), json.dumps(marker)[1:-1].encode())
)


def _supervisor() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop" / "supervisor"


def due(*, now: float) -> bool:
    ledger = session_review_lines.load()
    if session_review_lines.undecided(ledger):
        return True
    return (_supervisor() / "state.json").is_file() and now - ledger.get("collected_at", 0) >= _COLLECT_INTERVAL


def _legacy_sessions() -> Iterator[tuple[str, str | None, bool]]:
    """`a2-`の担当より前の登録記録。会話ID、所有ルート、オーケストレーターかを返す。 pyfltr: allow-comment(判断の理由)"""
    work = str(_supervisor() / "work")
    for path in sorted((state_paths.state_dir() / "agents-server" / "sessions").glob("*.json")):
        try:
            raw = session_review.read(path)
        except OSError, ValueError:
            continue
        info = raw.get("handoff_info")
        info = info if isinstance(info, dict) else raw
        root = info.get("owner_root_session_id") or raw.get("owner_root_session_id")
        orchestrator = info.get("cwd") == work and info.get("label") == launch_requests.SUPERVISOR_LABEL
        if isinstance(session_id := raw.get("session_id"), str):
            yield session_id, root if isinstance(root, str) else None, orchestrator


def _is_trial(caller: str) -> bool:
    environment = json.loads(caller).get("environment") or {}
    return environment.get(session_review.EVALUATION_SUBJECT_ENV) == "1"


def _process_loop_sessions(ledger: session_review_lines.Ledger) -> tuple[list[str], list[session_review_lines.Found]]:
    """作業場所はWIごとに違うため、常駐のオーケストレーターを起動した所有ルートの系譜で選ぶ。
    pyfltr: allow-comment(判断の理由)
    """
    legacy = list(_legacy_sessions())
    roots = {*ledger["roots"], *(root for _, root, orchestrator in legacy if orchestrator and root)}
    try:
        supervisor = session_review.read(_supervisor() / "state.json").get("supervisor_id")
    except FileNotFoundError:
        supervisor = None
    if isinstance(supervisor, str) and supervisor:
        roots.add(supervisor)
    ledger["roots"] = sorted(roots)
    sessions = [session_id for session_id, root, _ in legacy if root in roots]
    notices: list[session_review_lines.Found] = []
    if roots and agents_db.exists():
        with agents_db.connect() as connection, agents_db.snapshot(connection):
            agents = _agents(connection, roots)
            marks = ",".join("?" * len(agents))
            sessions += [
                row["conv_id"]
                for row in connection.execute(
                    f"SELECT conv_id FROM conversations WHERE agent_id IN ({marks})"  # noqa: S608
                    f" UNION SELECT conv_id FROM agents WHERE id IN ({marks}) AND conv_id IS NOT NULL",
                    (*agents, *agents),
                )
            ]
            last = ledger.get("notice_id", 0)
            for row in connection.execute(
                f"SELECT id,agent_id,body FROM messages WHERE kind='notice' AND id>? AND agent_id IN ({marks}) ORDER BY id",  # noqa: S608
                (last, *agents),
            ):
                body = str(json.loads(row["body"]).get("body") or "")
                notices += [
                    session_review_lines.Found(line, row["agent_id"])
                    for line in supervisor_inbox.notice_improvements(row["agent_id"], body)
                ]
                last = row["id"]
            ledger["notice_id"] = last
    return list(dict.fromkeys(sessions)), notices


def _agents(connection: sqlite3.Connection, roots: set[str]) -> list[str]:
    marks = ",".join("?" * len(roots))
    rows = connection.execute(f"SELECT id,caller FROM agents WHERE owner_root IN ({marks})", sorted(roots))  # noqa: S608
    return [row["id"] for row in rows if not _is_trial(row["caller"])]


def _record_paths(locator: session_record_paths.RecordLocator, session_id: str) -> list[pathlib.Path]:
    found = locator.find(session_id)
    if found is None:
        return []
    paths = list(found.paths)
    if found.engine == "claude":
        for path in found.paths:
            paths += sorted((path.with_suffix("") / "subagents").glob("*.jsonl"))
    return paths


def _utterances(entry: dict[str, Any]) -> list[str]:
    if agy_records.is_agy_entry(entry):
        entry = agy_records.normalize_entries([entry])[0]
    message = entry.get("message")
    if entry.get("type") == "assistant" and isinstance(message, dict):
        return session_record_data._text_blocks(message.get("content"))  # noqa: SLF001
    payload = entry.get("payload")
    if isinstance(payload, dict) and payload.get("type") == "message" and payload.get("role") == "assistant":
        blocks = payload.get("content")
        return [block["text"] for block in blocks or () if isinstance(block, dict) and isinstance(block.get("text"), str)]
    part = entry.get("part")
    if entry.get("type") == "text" and isinstance(part, dict) and isinstance(part.get("text"), str):
        return [part["text"]]
    return []


def _appended(path: pathlib.Path, position: int) -> tuple[list[str], int]:
    texts: list[str] = []
    size = path.stat().st_size
    if size < position:
        position = 0
    if size == position:
        return texts, position
    with path.open("rb") as stream:
        stream.seek(position)
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            position += len(raw)
            if not any(needle in raw for needle in _NEEDLES):
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if isinstance(entry, dict) and _recent(entry):
                texts += _utterances(entry)
    return texts, position


def _recent(entry: dict[str, Any]) -> bool:
    written = session_record_data._timestamp_value(entry.get("timestamp") or entry.get("created_at"))  # noqa: SLF001
    return written is None or written >= _SINCE


def _reviewed_runs() -> Iterator[session_review_lines.Found]:
    """台帳より前に振り返り済みの会話は次のbatchに入らないため、残っている準備結果から行を取り出す。
    pyfltr: allow-comment(判断の理由)
    """
    for path in sorted((session_review.directory() / "runs").glob("*.json")):
        batch = session_review.read(path)
        started = session_record_data._timestamp_value(batch.get("started_at"))  # noqa: SLF001
        if batch.get("status") != "completed" or started is None or started < _SINCE:
            continue
        for prepared in batch.get("prepared", ()):
            for field in ("improvement_lines", "reflection_candidate_lines"):
                for line in prepared.get(field) or ():
                    yield session_review_lines.Found(line, str(prepared.get("session_id")))


def collect(*, now: float) -> None:
    with session_review_lines.edit() as ledger:
        if not ledger.get("imported"):
            session_review_lines.add(ledger, _reviewed_runs(), now=now)
            ledger["imported"] = True
        sessions, notices = _process_loop_sessions(ledger)
        session_review_lines.add(ledger, notices, now=now)
        locator = session_record_paths.RecordLocator()
        positions: dict[str, int] = {}
        for session_id in sessions:
            for path in _record_paths(locator, session_id):
                try:
                    if path.stat().st_mtime < _SINCE.timestamp():
                        continue
                    texts, position = _appended(path, ledger["positions"].get(str(path), 0))
                except OSError:
                    if (known := ledger["positions"].get(str(path))) is not None:
                        positions[str(path)] = known
                    continue
                positions[str(path)] = position
                session_review_lines.add(ledger, (session_review_lines.Found(text, session_id) for text in texts), now=now)
        ledger["positions"] = positions
        ledger["collected_at"] = now
        session_review_lines.prune(ledger, now=now)


def prepared_lines(prepared: Iterable[dict[str, Any]]) -> list[session_review_lines.Found]:
    return [
        session_review_lines.Found(line, str(item.get("session_id")))
        for item in prepared
        for field in ("improvement_lines", "reflection_candidate_lines")
        for line in item.get(field) or ()
    ]


def select(prepared: Iterable[dict[str, Any]], *, backlog: bool, now: float) -> list[str]:
    """対象の会話の行を全部と、集めた行のうち未評価の古い順の分を選ぶ。残りは次のbatchが受け持つ。
    pyfltr: allow-comment(判断の理由)
    """
    with session_review_lines.edit() as ledger:
        own = session_review_lines.add(ledger, prepared_lines(prepared), now=now)
        waiting = [identifier for identifier in session_review_lines.undecided(ledger) if backlog or identifier in own]
        intake = _intake()
        handled = _handled_by_awi({identifier: ledger["lines"][identifier]["text"] for identifier in waiting})
        chosen = list(own)
        left = _BACKLOG_LIMIT
        for identifier in waiting:
            text = session_review_lines.comparable(ledger["lines"][identifier]["text"])
            if (receipt := intake.get(text)) is not None:
                session_review_lines.decide(ledger, identifier, "処置済み", receipt, now=now)
                continue
            if (awi := handled.get(identifier)) is not None:
                session_review_lines.decide(ledger, identifier, "処置済み", f"{awi}に同じ文がある", now=now)
            elif identifier not in own:
                if not left:
                    continue
                left -= 1
            if identifier not in own:
                chosen.append(identifier)
        return chosen


def _intake() -> dict[str, str]:
    try:
        records = session_review.read(state_paths.state_dir() / "improvement-intake.json")
    except FileNotFoundError:
        return {}
    found = {}
    for identifier, row in records.items():
        report, decision = row.get("report") or {}, row.get("decision") or {}
        wi = f"、{decision['wi']}" if decision.get("wi") else ""
        found[session_review_lines.comparable(str(report.get("observation") or ""))] = f"改善点の受付{identifier[:12]}{wi}"
    return found


def _handled_by_awi(lines: dict[str, str]) -> dict[str, str]:
    needles = {
        identifier: text
        for identifier, line in lines.items()
        if len(text := session_review_lines.comparable(line)) >= _MATCH_LENGTH
    }
    found: dict[str, str] = {}
    if not needles:
        return found
    first = _SINCE.strftime("%Y%m%d")
    for path in layout.iter_entry_paths(private_notes.default_private_notes()):
        if path.name[:8] < first:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        if re.search(r"(?m)^type: awi$", text.partition("\n---\n")[0]) is None:
            continue
        body = re.sub(r"[\s`]+", "", text)
        for identifier, needle in needles.items():
            if identifier not in found and needle in body:
                found[identifier] = path.name
    return found

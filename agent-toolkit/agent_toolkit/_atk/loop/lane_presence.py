from __future__ import annotations

import pathlib
import re
import time
from typing import Any

from agent_toolkit._atk.loop import snapshot
from agent_toolkit._atk.wi import deferred_merge
from agent_toolkit._common import private_notes, session_registry


def classify(rows: list[dict[str, Any]], ready: set[str]) -> tuple[list[str], list[str]]:
    running, idle = [], []
    for row in rows:
        if row.get("recovered") or "worker_running" not in row:
            continue
        name = row.get("display_lane") or row["lane"]
        sessions = [session_registry.resolve(key) for key in row.get("delegate_sessions", [])]
        if row["worker_running"] or any(item.state is session_registry.Resolution.RUNNING for item in sessions):
            running.append(name)
        elif any(item.resume_pending or item.state is session_registry.Resolution.UNREADABLE for item in sessions):
            continue
        elif remaining := sorted(ready.intersection(row["remaining_wis"])):
            idle.append(f"{name}（{row['lane']}）は担当停止。再開を判断する: {', '.join(remaining)}")
    return running, idle


def collect(notes: pathlib.Path | None = None) -> tuple[list[str], list[str]]:
    notes = notes or private_notes.default_private_notes()
    rows, unknown = resources()
    if not rows:
        return classify(rows, set()) if not unknown else ([], ["レーンまたは割当の一部を照合できない"])
    entries = snapshot.scan_entries(notes)
    ready: set[str] = set()
    queue = snapshot.scan_queue(notes, time.time(), entries, include_backlog=False, actionable=ready)
    return from_queue(entries, ready, unknown=unknown or queue is None, rows=rows)


def resources() -> tuple[list[dict[str, Any]], bool]:
    from agent_toolkit._atk import lane_cleanup  # noqa: PLC0415

    return lane_cleanup.summarize_resources(frozenset())


def from_queue(
    entries: list[Any] | None, ready: set[str], *, unknown: bool = False, rows: list[dict[str, Any]] | None = None
) -> tuple[list[str], list[str]]:
    if rows is None:
        rows, incomplete = resources()
        unknown |= incomplete
    ready = ready.difference(entry.path.name for entry in entries or [] if deferred_merge.observation_only(entry.text))
    running, idle = classify(rows, ready)
    if unknown:
        idle.append("レーンまたは割当の一部を照合できない")
    return running, idle


def report(text: str, running: list[str], idle: list[str]) -> str:
    heading = re.search(r"(?m)^##[ \t]+進行中の変更[ \t]*$", text)
    section = text[heading.end() :] if heading else text
    if re.search(r"(?:lane-|レーン)\s*\d+", section, re.IGNORECASE):
        raise ValueError("進行中の変更は作業内容だけを書く。レーンの稼働は自動で照合する")
    if not heading or not (running or idle):
        return text
    return "\n".join([text[: heading.end()], "稼働を確認したレーン: " + ("、".join(running) or "なし"), *idle, section])

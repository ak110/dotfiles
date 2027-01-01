from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from agent_toolkit._common import background_priority, file_times, host_homes, json_lines, session_record_paths
from agent_toolkit._common.session_record_data import _timestamp_value
from session_evidence_detail import _grep_events
from session_evidence_extract import _error_event, _load_records_checked, _unresolved_events, _UnresolvedRecord
from session_evidence_records import _collect_records

_HEAD_BYTES = 64 * 1024
_WORKERS = 4
_PARALLEL_RECORDS = 32


def touches_period(path: Path, stat: os.stat_result, since: datetime.datetime, boundary: datetime.datetime) -> bool:
    """記録は追記だけで育つため、最後の更新が期間より前の記録と、期間より後に始まった記録は読まない。
    pyfltr: allow-comment(外部制約)
    """
    if not file_times.maybe_written_after(stat, since.timestamp()):
        return False
    return not file_times.maybe_written_after(stat, boundary.timestamp()) or not _begins_after(path, boundary)


def _begins_after(path: Path, boundary: datetime.datetime) -> bool:
    try:
        with path.open("rb") as stream:
            head = stream.read(_HEAD_BYTES)
    except OSError:
        return False
    stamps = []
    for line in json_lines.split_lines(head[: head.rfind(b"\n") + 1]):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        stamp = _timestamp_value(entry.get("timestamp")) if isinstance(entry, dict) else None
        if stamp is not None:
            stamps.append(stamp)
    return bool(stamps) and min(stamps) > boundary


class _Found(NamedTuple):
    matches: list[dict[str, Any]]
    undated: int
    unresolved: list[_UnresolvedRecord]
    read: bool


class _Query(NamedTuple):
    pattern: re.Pattern[str]
    since: datetime.datetime
    boundary: datetime.datetime
    codex_home: Path

    def __call__(self, path: Path) -> _Found:
        loaded = _load_records_checked(str(path))
        if loaded.records is None and not path.exists():
            moved = session_record_paths.moved_codex_record(path, self.codex_home)
            if moved is not None:
                path = moved
                loaded = _load_records_checked(str(path))
        if loaded.records is None:
            failure = loaded.failure
            reason = failure.reason if failure else "読取失敗"
            return _Found(
                [], 0, [_UnresolvedRecord(str(path), 0, reason=reason, failure_line=failure.line if failure else None)], False
            )
        (item,), _ = _collect_records(str(path), loaded.records, self.codex_home, self.boundary, main_only=True)
        undated = [record for record in item.records if _timestamp_value(record.entry.get("timestamp")) is None]
        return _Found(
            [
                {**event, "record": item.record_id, "path": str(path)}
                for event in _grep_events(item.records, self.pattern, self.since, self.boundary)[:-1]
            ],
            _grep_events(undated, self.pattern, None, None)[-1]["count"],
            [_UnresolvedRecord(str(path), 0, reason=gap.reason, failure_line=gap.line) for gap in loaded.gaps],
            True,
        )


def _search(paths: list[Path], query: _Query) -> Iterator[_Found]:
    workers = min(_WORKERS, os.process_cpu_count() or 1)
    if workers < 2 or len(paths) < _PARALLEL_RECORDS:
        yield from map(query, paths)
        return
    with concurrent.futures.ProcessPoolExecutor(max_workers=workers, initializer=background_priority.start_pool_worker) as pool:
        yield from pool.map(query, paths, buffersize=workers * 2)


def scan_text(
    pattern: re.Pattern[str], since: datetime.datetime, boundary: datetime.datetime
) -> tuple[list[dict[str, Any]], int]:
    projects = host_homes.claude_config_dir() / "projects"
    codex_home = host_homes.codex_home().absolute()
    sessions, archive = session_record_paths.codex_record_roots(codex_home)
    unresolved: list[_UnresolvedRecord] = []

    def unreadable(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            unresolved.append(_UnresolvedRecord(str(error.filename), 0, reason=str(error)))

    listed: dict[str, Path] = {}
    # Codexは会話の保管と解除で記録を移すため、両方向の移動を見つけられるよう保管先を前後に調べる。
    # pyfltr: allow-comment(外部制約)
    for root in (projects, archive, sessions, archive):
        for directory, _, names in root.walk(on_error=unreadable):
            for name in names:
                if name.endswith(session_record_paths.RECORD_SUFFIX) and (
                    root == projects or name.startswith(session_record_paths.CODEX_ROLLOUT_PREFIX)
                ):
                    listed[str(directory / name) if root == projects else name] = directory / name
    selected = []
    for path in listed.values():
        try:
            if path.is_relative_to(projects):
                stat = path.stat()
            else:
                path, stat = session_record_paths.read_codex_record(path, codex_home, os.stat)
        except OSError as error:
            unresolved.append(_UnresolvedRecord(str(path), 0, reason=str(error)))
            continue
        if touches_period(path, stat, since, boundary):
            selected.append(path)
    matches: list[dict[str, Any]] = []
    undated = read = 0
    for found in _search(selected, _Query(pattern, since, boundary, codex_home)):
        matches.extend(found.matches)
        undated += found.undated
        unresolved.extend(found.unresolved)
        read += found.read
    matches.sort(key=lambda event: (_timestamp_value(event["timestamp"]) or boundary, event["path"], event["line"]))
    diagnostics = _unresolved_events(list(dict.fromkeys(unresolved)))
    roots = [str(root) for root in (projects, sessions, archive)]
    if not listed or (selected and not read):
        reason = "会話の記録がない" if not listed else f"期間に当たる{len(selected)}件の記録を1件も読めない"
        error = _error_event(
            f"語句を探せない: {reason}: {'、'.join(roots)}",
            next_action="記録を持つホストで、`CLAUDE_CONFIG_DIR`・`CODEX_HOME`と記録の読取権限を確かめて再実行する",
        )
        return [*diagnostics, error], 2
    summary = {
        "kind": "summary",
        "count": len({(event["path"], event["line"]) for event in matches}),
        "scan_roots": roots,
        "since": since.astimezone().isoformat(),
        "observation_boundary": boundary.astimezone().isoformat(),
        "record_count": read,
        "listed_record_count": len(listed),
        "undated_match_count": undated,
        "unresolved_record_count": len({event["record"] for event in diagnostics}),
    }
    return [*matches, *diagnostics, summary], 0

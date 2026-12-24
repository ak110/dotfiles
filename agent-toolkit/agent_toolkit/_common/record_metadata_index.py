"""全記録（Codexの履歴で約1万件・20GB超）を照会のたびに解析し直すと、仕事量が記録の総量に比例する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from agent_toolkit._common import derived_index
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.session_family import _RecordLoadFailure, _Runtime, _scan_record_metadata, _timestamp_value


class RecordSummary(NamedTuple):
    runtime: _Runtime | None
    record_id: str
    thread_id: str | None
    start_value: Any
    end_value: Any
    child_references: tuple[tuple[str, int], ...]
    failure: _RecordLoadFailure | None
    is_subagent: bool

    @property
    def start(self) -> datetime | None:
        return _timestamp_value(self.start_value)

    @property
    def end(self) -> datetime | None:
        return _timestamp_value(self.end_value)

    @property
    def child_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(child for child, _ in self.child_references))


def summaries(root: Path, runtime: str, paths: list[Path]) -> dict[Path, RecordSummary]:
    name = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:32]
    index = _state_paths.state_dir() / "session-review" / "record-index" / f"{runtime}-{name}.json"
    listed = []
    unindexed = {}

    def derive(_key: str, path: Path) -> RecordSummary | None:
        value = _summary(path)
        # 読取自体の失敗はstatが同じまま復旧し得るので、その回の欠測にだけ使う。 pyfltr: allow-comment(判断の理由)
        if value.failure is not None and value.failure.line is None:
            unindexed[path] = value
            return None
        return value

    for path in paths:
        try:
            listed.append((str(path), path, derived_index.identity(path.stat())))
        except OSError:
            unindexed[path] = _summary(path)
    values = derived_index.refreshed(index, derived_index.code_version(__name__), listed, derive, _encode, _decode)
    return {path: unindexed[path] if path in unindexed else values[str(path)] for path in paths}


def _summary(path: Path) -> RecordSummary:
    meta = _scan_record_metadata(path)
    return RecordSummary(
        meta.runtime,
        meta.record_id,
        meta.thread_id,
        meta.start_value,
        meta.end_value,
        meta.child_references,
        meta.failure,
        meta.is_subagent,
    )


def _encode(summary: RecordSummary) -> list[Any]:
    return [
        *summary[:5],
        [list(reference) for reference in summary.child_references],
        None if summary.failure is None else list(summary.failure),
        summary.is_subagent,
    ]


def _decode(fields: list[Any]) -> RecordSummary:
    runtime, record_id, thread_id, start_value, end_value, references, failure, is_subagent = fields
    return RecordSummary(
        runtime,
        record_id,
        thread_id,
        start_value,
        end_value,
        tuple((child, line) for child, line in references),
        None if failure is None else _RecordLoadFailure(*failure),
        is_subagent,
    )

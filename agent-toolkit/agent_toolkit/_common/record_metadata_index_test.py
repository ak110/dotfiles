from __future__ import annotations

import json
import os
import pathlib
import shutil
import time

import pytest

from agent_toolkit._common import derived_index, record_metadata_index, record_metadata_scan
from agent_toolkit._testing.session_evidence_support import (
    codex_tool_result_entry,
    codex_tool_use_entry,
    timestamped_entry,
    write_jsonl,
)

_SETTLED = time.time() - 3600
_CHILD = "11111111-1111-4111-8111-111111111111"


def _settle(*paths: pathlib.Path, offset: int = 0) -> None:
    for path in paths:
        os.utime(path, (_SETTLED + offset, _SETTLED + offset))


def _record(root: pathlib.Path, name: str, *, child: str | None = None) -> pathlib.Path:
    entries = [timestamped_entry("2026-10-06T00:00:00Z", name)]
    if child is not None:
        timestamp = "2026-10-06T00:01:00Z"
        entries.extend([codex_tool_use_entry(timestamp, "start", child), codex_tool_result_entry(timestamp, "start", child)])
    path = root / f"{name}.jsonl"
    write_jsonl(path, entries)
    return path


def _expected(path: pathlib.Path) -> record_metadata_index.RecordSummary:
    meta = record_metadata_scan._scan_record_metadata(path)
    return record_metadata_index.RecordSummary(
        meta.runtime,
        meta.record_id,
        meta.thread_id,
        meta.start_value,
        meta.end_value,
        meta.child_references,
        meta.failure,
        meta.is_subagent,
    )


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scanned: list[str] = []
    scan = record_metadata_scan._scan_record_metadata

    def counting(path: pathlib.Path) -> record_metadata_scan._RecordMetadata:
        scanned.append(path.stem)
        return scan(path)

    monkeypatch.setattr(record_metadata_scan, "_scan_record_metadata", counting)
    return scanned


def test_summaries_equal_the_record_scan(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "records"
    paths = [_record(root, "parent", child=_CHILD), _record(root, "plain")]
    broken = root / "broken.jsonl"
    broken.write_text('{"type": "user"}\n{"truncated', encoding="utf-8")
    paths.append(broken)
    _settle(*paths)
    paths.append(root / "vanished.jsonl")
    expected = {path: _expected(path) for path in paths}
    assert expected[paths[0]].child_references and expected[broken].failure and expected[paths[-1]].failure
    for _ in range(2):
        assert record_metadata_index.summaries(root, "claude", paths) == expected


@pytest.mark.parametrize("count", [5, 50])
def test_unchanged_records_are_not_scanned_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    root = tmp_path / "records"
    paths = [_record(root, f"session-{index}") for index in range(count)]
    _settle(*paths)
    scanned = _count_scans(monkeypatch)
    record_metadata_index.summaries(root, "claude", paths)
    assert len(scanned) == count
    scanned.clear()
    record_metadata_index.summaries(root, "claude", paths)
    assert not scanned
    _record(root, "session-0", child=_CHILD)
    _settle(paths[0], offset=1)
    summaries = record_metadata_index.summaries(root, "claude", paths)
    assert scanned == ["session-0"]
    assert summaries[paths[0]] == _expected(paths[0]) and summaries[paths[0]].child_references


@pytest.mark.parametrize(
    ("module", "addition", "rescanned"),
    [
        *((module, "\nCHANGED = True\n", False) for module in ("agents_db", "storage_locations", "diagnostic_redaction")),
        ("session_family", "\nCHANGED = True\n", False),
        ("record_metadata_scan", "\n# 説明だけの変更\n", False),
        *((module, "\nCHANGED = True\n", True) for module in ("record_metadata_scan", "session_record_data", "session_ids")),
        *((module, "\nCHANGED = True\n", True) for module in ("agents_server_tools", "bash_invocations", "derived_index")),
    ],
)
def test_only_changes_to_the_scanning_code_scan_unchanged_records_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, module: str, addition: str, rescanned: bool
) -> None:
    package = tmp_path / "package"
    shutil.copytree(
        pathlib.Path(derived_index.__file__).parent,
        package / "agent_toolkit" / "_common",
        ignore=shutil.ignore_patterns("__pycache__", "*_test.py"),
    )
    monkeypatch.setattr(derived_index, "_PACKAGE_ROOT", package)
    derived_index.code_version.cache_clear()
    root = tmp_path / "records"
    paths = [_record(root, f"session-{index}") for index in range(3)]
    _settle(*paths)
    scanned = _count_scans(monkeypatch)
    try:
        first = record_metadata_index.summaries(root, "claude", paths)
        scanned.clear()
        with (package / "agent_toolkit" / "_common" / f"{module}.py").open("a", encoding="utf-8") as file:
            file.write(addition)
        derived_index.code_version.cache_clear()
        assert record_metadata_index.summaries(root, "claude", paths) == first
    finally:
        derived_index.code_version.cache_clear()
    assert sorted(scanned) == (["session-0", "session-1", "session-2"] if rescanned else [])


@pytest.mark.parametrize("content", ["{", '{"version": 2, "code": "x", "entries": {}}', "short-values"])
def test_broken_index_is_ignored(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    root = tmp_path / "records"
    paths = [_record(root, "parent", child=_CHILD)]
    _settle(*paths)
    record_metadata_index.summaries(root, "claude", paths)
    (index,) = (tmp_path / "home").rglob("record-index/*.json")
    if content == "short-values":
        saved = json.loads(index.read_text(encoding="utf-8"))
        content = json.dumps({**saved, "entries": {key: value[:5] for key, value in saved["entries"].items()}})
    index.write_text(content, encoding="utf-8")
    expected = {paths[0]: _expected(paths[0])}
    scanned = _count_scans(monkeypatch)
    assert record_metadata_index.summaries(root, "claude", paths) == expected
    assert scanned == ["parent"]


def test_recently_written_record_is_scanned_until_it_settles(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "records"
    paths = [_record(root, "fresh")]
    os.utime(paths[0], (time.time() + 60, time.time() + 60))
    scanned = _count_scans(monkeypatch)
    for _ in range(2):
        record_metadata_index.summaries(root, "claude", paths)
    assert scanned == ["fresh", "fresh"]
    _settle(*paths)
    for _ in range(2):
        record_metadata_index.summaries(root, "claude", paths)
    assert scanned == ["fresh", "fresh", "fresh"]

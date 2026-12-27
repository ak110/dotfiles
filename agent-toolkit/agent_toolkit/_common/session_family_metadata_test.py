import datetime
import json
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._common import session_family as family
from agent_toolkit._common import session_record_data
from agent_toolkit._common.record_metadata_scan import (
    _agents_server_call_ids,
    _scan_record_metadata,
    _thread_ids_from_record,
)
from agent_toolkit._common.session_family import _collect_records, _load_records_checked
from agent_toolkit._testing.session_evidence_support import (
    agy_step,
    codex_tool_result_entry,
    codex_tool_use_entry,
    write_jsonl,
)


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"])
@pytest.mark.parametrize("damage", [None, b"not-json", b"\xff", "partial-json", "partial-utf8"])
def test_metadata_matches_checked_jsonl_boundary(tmp_path: Path, ending: bytes, damage: bytes | str | None) -> None:
    path = tmp_path / "rollout-test.jsonl"
    raw = json.dumps(
        {
            "timestamp": "2026-10-01T00:00:00Z",
            "ordinal": 7,
            "type": "response_item",
            "payload": {"text": "日本語\u2028本文"},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    lines = [b"", b"42", raw]
    if isinstance(damage, bytes):
        lines.append(damage)
    elif damage:
        partial = raw[: raw.index("本".encode()) + 1] if damage == "partial-utf8" else raw[:-4]
        lines.extend([partial, b"", raw])
    path.write_bytes(ending.join(lines) + ending)
    loaded = _load_records_checked(str(path))
    meta = _scan_record_metadata(path)
    assert loaded.records is not None and loaded.failure is None
    assert [gap.line for gap in loaded.gaps] == ([2, 4] if isinstance(damage, bytes) else [2])
    assert meta.failure == loaded.gaps[0]
    assert meta.record_count == len(loaded.records)
    assert meta.recoveries == loaded.recoveries
    assert [record.line for record in loaded.records] == ([3, 6] if isinstance(damage, str) else [3])
    assert meta.runtime == "codex"
    assert meta.start == datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC)
    assert meta.start_value == meta.end_value == "2026-10-01T00:00:00Z"
    if isinstance(damage, str):
        assert meta.recoveries[0].line == 4 and meta.recoveries[0].superseded_by == 6


@pytest.mark.parametrize("runtime", ["claude", "codex", "agy"])
def test_metadata_extracts_references_without_body_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    path = tmp_path / "record.jsonl"
    timestamp = "2026-10-01T00:00:00Z"
    if runtime == "claude":
        entries = [
            codex_tool_result_entry(timestamp, "start", "child"),
            codex_tool_use_entry(timestamp, "start", "child"),
        ]
    elif runtime == "codex":
        entries = [
            {"type": "session_meta", "payload": {"id": "physical", "source": {"subagent": {}}}},
            {
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "start", "output": '{"session_id":"child"}'},
            },
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "mcp__agents_server__start", "call_id": "start"},
            },
            {"type": "event_msg", "payload": {"type": "SubAgentActivity", "agent_thread_id": "native-child"}},
        ]
    else:
        entries = [
            agy_step(
                1,
                "PLANNER_RESPONSE",
                "DONE",
                tool_calls=[{"name": "invoke_subagent", "id": "start", "args": {"prompt": "大きな本文"}}],
            ),
            agy_step(2, "GENERIC", "DONE", content='{"session_id":"child"}'),
        ]
    write_jsonl(path, entries)
    loaded = _load_records_checked(str(path))
    assert loaded.records is not None
    calls = _agents_server_call_ids(loaded.records)
    expected = tuple(dict.fromkeys(child for record in loaded.records for child in _thread_ids_from_record(record, calls)))

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("メタ索引が全量本文の読込を使用した")

    monkeypatch.setattr(session_record_data, "_load_records_checked", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    meta = _scan_record_metadata(path)
    assert meta.failure is None
    assert meta.runtime == runtime
    assert meta.child_ids == expected
    assert "child" in meta.child_ids
    assert meta.is_subagent == (runtime == "codex")
    assert not any(isinstance(value, (dict, list)) for value in meta)


def _codex_line(ordinal: int) -> bytes:
    return json.dumps(
        {"timestamp": "2026-11-11T21:36:18Z", "ordinal": ordinal, "type": "event_msg", "payload": {"type": "x"}},
        separators=(",", ":"),
    ).encode("utf-8")


_FRAGMENTS = [b"\0" * 2153 + b"RWQYfwj4lFRS", b"\0" * 1313 + b"AUKfgHHqcc88"]


def test_zero_filled_fragments_are_excluded_between_consecutive_ordinals(tmp_path: Path) -> None:
    path = tmp_path / "rollout-zero.jsonl"
    path.write_bytes(b"\n".join([_codex_line(3), *_FRAGMENTS, _codex_line(4)]) + b"\n")
    loaded = _load_records_checked(str(path))
    meta = _scan_record_metadata(path)
    assert loaded.failure is None and meta.failure is None
    assert loaded.records is not None
    assert [record.line for record in loaded.records] == [1, 4]
    assert [tuple(item) for item in loaded.recoveries] == [
        (2, 4, 4, "event_msg", len(_FRAGMENTS[0]), "zero-filled-skipped"),
        (3, 4, 4, "event_msg", len(_FRAGMENTS[1]), "zero-filled-skipped"),
    ]
    assert meta.recoveries == loaded.recoveries


@pytest.mark.parametrize(
    ("lines", "failure_line"),
    [
        pytest.param([_codex_line(3), *_FRAGMENTS, _codex_line(5)], 2, id="ordinal-gap"),
        pytest.param([*_FRAGMENTS, _codex_line(4)], 1, id="no-previous-record"),
        pytest.param([_codex_line(3), *_FRAGMENTS], 2, id="ends-with-fragment"),
        pytest.param([_codex_line(3), *_FRAGMENTS, b'{"type":"event_msg"}'], 2, id="next-without-ordinal"),
        pytest.param([_codex_line(3), *_FRAGMENTS, _codex_line(4)[:-3]], 2, id="next-broken"),
        pytest.param([b'{"type":"user"}', *_FRAGMENTS, _codex_line(4)], 2, id="previous-without-ordinal"),
    ],
)
def test_zero_filled_fragments_are_reported_when_gap_cannot_be_ruled_out(
    tmp_path: Path, lines: list[bytes], failure_line: int
) -> None:
    path = tmp_path / "rollout-zero.jsonl"
    path.write_bytes(b"\n".join(lines) + b"\n")
    loaded = _load_records_checked(str(path))
    assert loaded.records
    assert loaded.gaps[0].line == failure_line
    assert _scan_record_metadata(path).failure == loaded.gaps[0]


def test_metadata_keeps_ids_before_unreadable_row(tmp_path: Path) -> None:
    path = tmp_path / "rollout-broken.jsonl"
    write_jsonl(
        path,
        [
            {"type": "session_meta", "payload": {"id": "parent"}},
            {"type": "event_msg", "payload": {"type": "SubAgentActivity", "agent_thread_id": "child"}},
        ],
    )
    with path.open("ab") as stream:
        stream.write(b"\xff\n")
    meta = _scan_record_metadata(path)
    assert meta.failure is not None and meta.failure.line == 3
    assert meta.record_id == "codex:parent" and meta.child_ids == ("child",)
    assert meta.record_count == 2


@pytest.mark.parametrize("mode", ["subagent", "session"])
def test_family_reads_the_rest_of_a_damaged_child(tmp_path: Path, mode: str) -> None:
    parent = tmp_path / "parent.jsonl"
    timestamp = "2026-10-01T00:00:00Z"
    entries = [codex_tool_use_entry(timestamp, "start", "child"), codex_tool_result_entry(timestamp, "start", "child")]
    if mode == "subagent":
        entries = [{"type": "user", "message": {"role": "user", "content": "依頼"}}]
        child = parent.with_suffix("") / "subagents/agent-child.jsonl"
    else:
        child = tmp_path / "child.jsonl"
    write_jsonl(parent, entries)
    child.parent.mkdir(parents=True, exist_ok=True)
    child.write_bytes(b"{}\n{broken}\n")
    loaded = _load_records_checked(str(parent))
    assert loaded.records is not None

    def resolve(_session_id: str, **_kwargs: Any) -> tuple[Path, family._Runtime]:
        return child, "claude"

    collected, unresolved = _collect_records(str(parent), loaded.records, session_resolver=resolve)
    assert not unresolved
    assert [len(item.records) for item in collected] == [len(entries), 1]
    assert [[gap.line for gap in item.gaps] for item in collected] == [[], [2]]


@pytest.mark.parametrize(("engine", "runtime"), [("agy", "agy"), ("opencode", "opencode")])
def test_input_row_is_attributed_to_its_engine(tmp_path: Path, engine: str, runtime: str) -> None:
    entry = {"type": "agent_toolkit_input", "engine": engine, "prompt": ""}
    path = tmp_path / "record.jsonl"
    write_jsonl(path, [entry])

    assert session_record_data._detect_runtime([entry]) == runtime
    assert _scan_record_metadata(path).runtime == runtime

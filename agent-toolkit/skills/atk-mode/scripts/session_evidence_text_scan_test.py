import pathlib

import pytest
import session_review_evidence as evidence
from agent_toolkit._common import host_homes
from agent_toolkit._testing.session_evidence_support import (
    assistant_text,
    claude_call,
    codex_item,
    codex_tool_result_entry,
    read_jsonl,
    timestamped_entry,
    write_jsonl,
)

_BEFORE = "2026-12-21T10:00:00Z"
_WITHIN = "2026-12-21T12:00:00Z"
_AFTER = "2026-12-21T14:00:00Z"
_QUERY = ["--scan-all", "--since", "2026-12-21T11:00:00Z", "--observation-boundary", "2026-12-21T13:00:00Z", "--grep"]


def _codex_text(timestamp: str, role: str, text: str) -> dict:
    return codex_item(timestamp, {"type": "message", "role": role, "content": [{"type": "output_text", "text": text}]})


def test_scan_all_finds_text_of_every_project_and_runtime_within_the_period(capsys: pytest.CaptureFixture[str]) -> None:
    projects = host_homes.claude_config_dir() / "projects"
    codex = host_homes.codex_home()
    first = projects / "one/a.jsonl"
    delegated = projects / "two/b/subagents/agent-1.jsonl"
    active = codex / "sessions/2026/12/21/rollout-x-active.jsonl"
    archived = codex / "archived_sessions/rollout-x-archived.jsonl"
    write_jsonl(
        first,
        [
            timestamped_entry(_BEFORE, "失敗した 前"),
            timestamped_entry(_WITHIN, "失敗した 依頼"),
            claude_call(_WITHIN, "call", "Bash", {"command": "pwd"}),
            codex_tool_result_entry(_WITHIN, "call", "失敗した 結果"),
            timestamped_entry(_AFTER, "失敗した 後"),
        ],
    )
    write_jsonl(delegated, [{"timestamp": _WITHIN, **assistant_text("失敗した 委譲先の発言")}])
    write_jsonl(projects / "two/later.jsonl", [timestamped_entry(_AFTER, "失敗した 後に始めた会話")])
    for path in (active, archived):
        write_jsonl(
            path,
            [
                {"type": "session_meta", "timestamp": _WITHIN, "payload": {"id": path.stem.removeprefix("rollout-x-")}},
                _codex_text(_WITHIN, "assistant", "失敗した 担当の発言"),
            ],
        )
    assert evidence.main([*_QUERY, "失敗し."]) == 0
    events = read_jsonl(capsys, raw=True)
    found = sorted((event["path"], event["line"]) for event in events if event["kind"] == "match")
    assert found == sorted([(str(first), 2), (str(first), 4), (str(delegated), 1), (str(active), 2), (str(archived), 2)])
    assert events[-1]["count"] == 5 and events[-1]["record_count"] == 4 and events[-1]["listed_record_count"] == 5

    assert evidence.main([*_QUERY, "該当しない語"]) == 0
    (summary,) = read_jsonl(capsys, raw=True)
    assert summary["kind"] == "summary" and summary["count"] == 0 and summary["record_count"] == 4


@pytest.mark.parametrize("broken", [False, True])
def test_scan_all_fails_when_no_record_can_be_searched(capsys: pytest.CaptureFixture[str], broken: bool) -> None:
    path: pathlib.Path = host_homes.claude_config_dir() / "projects/one/a.jsonl"
    if broken:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff")
    assert evidence.main([*_QUERY, "語句"]) == 2
    events = read_jsonl(capsys, raw=True)
    assert events[-1]["kind"] == "error"
    assert [event["record"] for event in events[:-1]] == ([str(path)] if broken else [])


@pytest.mark.parametrize(
    "args", [["--scan-all", "--grep", "語句"], [*_QUERY, ""], [*_QUERY, "("], [*_QUERY, "語句", "--stats"]]
)
def test_scan_all_rejects_an_incomplete_text_query(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert evidence.main(args) == 2
    assert read_jsonl(capsys, raw=True)[-1]["kind"] == "error"

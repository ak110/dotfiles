import json
import pathlib
from typing import Any

import pytest
import session_review_evidence as evidence
from agent_toolkit._testing import delegated_threads
from agent_toolkit._testing.helpers import _write_transcript
from agent_toolkit._testing.session_evidence_support import read_jsonl, write_subagent

_SUMMARY_KINDS = {
    "record-provenance",
    "unresolved-record",
    "unresolved-delegation",
    "stats-total",
    "stats-summary",
    "stats-subagent",
    "stats-agent-thread",
}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (["--context-at", "2", "--phrase=条文"], ["--detail", "1"]),
        (["--context-at", "2", "--phrase=条文"], ["--stats"]),
        (["--fixed-string", "条文"], ["--grep", "条文"]),
        (["--fixed-string", "条文"], ["--detail", "1"]),
    ],
)
def test_compatible_queries_preserve_results(tmp_path: pathlib.Path, capsys, left, right) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "timestamp": "2026-10-01T00:00:00Z", "message": {"role": "user", "content": "条文"}},
            {"type": "user", "timestamp": "2026-10-01T00:00:01Z", "message": {"role": "user", "content": "事象"}},
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "delegate",
                            "name": "mcp__agents_server__start",
                            "input": {"engine": "codex"},
                        }
                    ],
                },
            },
            {
                "type": "user",
                "toolUseResult": {"session_id": "unresolved-child"},
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "delegate", "content": "起動"}]},
            },
        ],
    )
    expected = []
    for query in (left, right):
        assert evidence.main([str(transcript), *query]) == 0
        expected.extend(read_jsonl(capsys, raw=True))
    assert evidence.main([str(transcript), *left, *right]) == 0
    actual = read_jsonl(capsys, raw=True)
    assert all(event in actual for event in expected)
    provenance = [event for event in actual if event["kind"] == "record-provenance"]
    assert len(provenance) == len({event["record"] for event in provenance})
    unresolved = [event for event in actual if event["kind"] == "unresolved-record"]
    assert len(unresolved) == len({(event["record"], event["line"]) for event in unresolved})


def test_detail_opens_only_main_until_a_child_is_requested(tmp_path: pathlib.Path, capsys, monkeypatch) -> None:
    family = delegated_threads.write_delegated_threads(tmp_path)
    projects = family.home / ".claude/projects"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(projects.parent))
    monkeypatch.setenv("CODEX_HOME", str(family.codex_home))
    missing = {"11111111-aaaa-4444-8000-111111111111", "22222222-aaaa-4444-8000-222222222222"}
    for identity in sorted(missing):
        delegated_threads.append_launch(family, identity)
    opened = set()
    listings = []
    original_open = pathlib.Path.open
    original_iterdir = pathlib.Path.iterdir

    def track(path: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
        if path.suffix == ".jsonl":
            opened.add(path)
        return original_open(path, *args, **kwargs)

    def listing(path):
        if path == projects:
            listings.append(path)
        return original_iterdir(path)

    monkeypatch.setattr(pathlib.Path, "open", track)
    monkeypatch.setattr(pathlib.Path, "iterdir", listing)
    main = str(family.transcript)
    args = [
        main,
        "--detail",
        "main:1-2",
        "--detail",
        "3",
        "--detail",
        f"claude:{family.transcript.stem}:4",
        "--detail",
        f"{main}:5",
    ]
    assert evidence.main(args) == 0
    assert [row["line"] for row in read_jsonl(capsys)] == [1, 2, 3, 4, 5]
    assert opened == {family.transcript}
    assert evidence.main([*args, "--detail", f"claude:{delegated_threads.CLAUDE_THREAD_ID}:1"]) == 0
    assert read_jsonl(capsys)[-1]["text"] == "委譲先への依頼"
    assert projects / "repo" / f"{delegated_threads.CLAUDE_THREAD_ID}.jsonl" in opened
    assert len(listings) <= 1
    listings.clear()
    assert evidence.main([main, "--grep", "委譲先"]) == 0
    events = read_jsonl(capsys, raw=True)
    assert {row["record"] for row in events if row["kind"] == "unresolved-record"} == missing
    assert len(listings) <= 1


def test_combined_query_preserves_error(tmp_path: pathlib.Path, capsys) -> None:
    transcript = _write_transcript(tmp_path, [{"type": "user", "message": {"role": "user", "content": "条文"}}])
    assert evidence.main([str(transcript), "--context-at", "99", "--phrase=x", "--detail", "1"]) == 2
    events = read_jsonl(capsys)
    assert {event["kind"] for event in events} >= {"error", "detail"}


@pytest.mark.parametrize("query", [["--grep", "x", "--user-events"], ["--hook-notices", "--user-events"]])
def test_ambiguous_queries_explain_conflict(capsys, query) -> None:
    assert evidence.main(["/unused", *query]) == 2
    (event,) = read_jsonl(capsys, raw=True)
    assert "summary" in event["text"]
    assert event["next_action"]


def test_stats_summary_preserves_complete_summary_events(tmp_path: pathlib.Path, capsys) -> None:
    transcript = _write_transcript(
        tmp_path,
        [
            {"type": "user", "timestamp": "2026-10-01T00:00:00Z", "message": {"role": "user", "content": "依頼"}},
            {"type": "assistant", "timestamp": "2026-10-01T00:00:01Z", "message": {"role": "assistant", "content": "結果"}},
        ],
    )
    assert evidence.main([str(transcript), "--stats"]) == 0
    full = read_jsonl(capsys, raw=True)
    assert evidence.main([str(transcript), "--stats", "--summary-only"]) == 0
    summary = read_jsonl(capsys, raw=True)
    assert summary == [event for event in full if event["kind"] in _SUMMARY_KINDS]


def test_stats_summary_includes_claude_and_codex_delegates(tmp_path: pathlib.Path, capsys, monkeypatch) -> None:
    family = delegated_threads.write_delegated_threads(tmp_path)
    write_subagent(
        family.transcript.with_suffix("") / "subagents",
        "agent-native",
        [
            {
                "type": "assistant",
                "isSidechain": True,
                "timestamp": "2026-09-06T00:00:10Z",
                "message": {"role": "assistant", "content": "完了"},
            }
        ],
    )
    monkeypatch.setenv("HOME", str(family.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(family.home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(family.codex_home))
    arguments = [str(family.transcript), "--stats"]
    assert evidence.main(arguments) == 0
    full = read_jsonl(capsys, raw=True)
    assert evidence.main([*arguments, "--summary-only"]) == 0
    summary = read_jsonl(capsys, raw=True)
    assert summary == [event for event in full if event["kind"] in _SUMMARY_KINDS]
    assert {event["kind"] for event in summary} >= {"stats-total", "stats-summary", "stats-subagent", "stats-agent-thread"}


@pytest.mark.parametrize("query", [["--tool-calls"], ["--stats"], ["--detail", f"codex:{delegated_threads.CODEX_THREAD_ID}:3"]])
def test_user_events_combination_keeps_delegate_queries(tmp_path: pathlib.Path, capsys, monkeypatch, query) -> None:
    family = delegated_threads.write_delegated_threads(tmp_path)
    monkeypatch.setenv("HOME", str(family.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(family.home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(family.codex_home))
    (family.home / ".claude/projects/repo" / f"{delegated_threads.CLAUDE_THREAD_ID}.jsonl").unlink()
    expected = []
    for options in (["--user-events"], query):
        assert evidence.main([str(family.transcript), *options]) == 0
        expected.extend(read_jsonl(capsys, raw=True))
    assert evidence.main([str(family.transcript), "--user-events", *query]) == 0
    actual = read_jsonl(capsys, raw=True)
    assert all(event in actual for event in expected)
    if query == ["--stats"]:
        assert any(event.get("session_id") == delegated_threads.CODEX_THREAD_ID for event in actual)
    else:
        assert any(event.get("record") == f"codex:{delegated_threads.CODEX_THREAD_ID}" for event in actual)


@pytest.mark.parametrize(
    ("source", "family_kind"),
    [
        (source, kind)
        for source in ("positional", "transcript", "claude-session-id")
        for kind in ("parent", "native", "delegates")
    ]
    + [(source, "parent") for source in ("codex-positional", "codex-transcript", "codex-thread-id")],
)
def test_stats_summary_input_routes_and_unresolved_diagnostics(
    tmp_path: pathlib.Path, capsys, monkeypatch, source, family_kind
) -> None:
    family = delegated_threads.write_delegated_threads(tmp_path)
    monkeypatch.setenv("HOME", str(family.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(family.home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(family.codex_home))
    transcript = family.home / ".claude/projects/repo" / family.transcript.name
    family.transcript.replace(transcript)
    if source.startswith("codex-"):
        transcript = next(family.codex_home.rglob("*.jsonl"))
        arguments = {
            "codex-positional": [str(transcript)],
            "codex-transcript": ["--transcript", str(transcript)],
            "codex-thread-id": ["--codex-thread-id", delegated_threads.CODEX_THREAD_ID],
        }[source]
    else:
        arguments = {
            "positional": [str(transcript)],
            "transcript": ["--transcript", str(transcript)],
            "claude-session-id": ["--claude-session-id", delegated_threads.MAIN_SESSION_ID],
        }[source]
    if family_kind != "delegates" and not source.startswith("codex-"):
        entries = [{"type": "user", "timestamp": "2026-09-06T00:00:00Z", "message": {"role": "user", "content": "依頼"}}]
        transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    if family_kind == "native":
        write_subagent(
            transcript.with_suffix("") / "subagents",
            "agent-child",
            [{"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": "委譲結果"}}],
        )
    if family_kind == "delegates" and source != "codex-thread-id":
        (family.home / ".claude/projects/repo" / f"{delegated_threads.CLAUDE_THREAD_ID}.jsonl").unlink()
    assert evidence.main([*arguments, "--stats"]) == 0
    full = read_jsonl(capsys, raw=True)
    assert evidence.main([*arguments, "--stats", "--summary-only"]) == 0
    summary = read_jsonl(capsys, raw=True)
    assert summary == [event for event in full if event["kind"] in _SUMMARY_KINDS]
    assert {event["kind"] for event in summary} >= {"stats-total", "stats-summary"}
    if family_kind == "native":
        assert any(event["kind"] == "stats-subagent" for event in summary)
    if family_kind == "delegates" and source != "codex-thread-id":
        assert any(event["kind"] == "unresolved-record" for event in summary)
        assert any(event["kind"] == "stats-agent-thread" for event in summary)

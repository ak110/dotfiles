import datetime
import json
import os
import pathlib

import pytest
import session_evidence_failures
import session_review_evidence as evidence
import session_review_prepare as prepare


def _rows(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _entries(error=True):
    return [
        {
            "type": "assistant",
            "timestamp": "2026-11-01T01:00:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "call", "name": "Bash", "input": {"command": "broken"}}],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-11-01T01:00:01Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call", "is_error": error, "content": "Exit code 2\n失敗文言"}
                ],
            },
        },
    ]


def test_scan_failure_window(tmp_path: pathlib.Path, capsys):
    for project, error in [("a", True), ("b", False)]:
        path = tmp_path / project / "session.jsonl"
        path.parent.mkdir()
        path.write_text("\n".join(json.dumps(entry) for entry in _entries(error)), encoding="utf-8")
    args = [
        "--scan-claude-projects",
        str(tmp_path),
        "--tool-calls",
        "--failure-fixed-string",
        "失敗文言",
        "--since",
        "2026-11-01T00:00:00Z",
        "--observation-boundary",
        "2026-11-01T02:00:00Z",
    ]
    assert evidence.main(args) == 0
    calls = [row for row in _rows(capsys) if row["kind"] == "tool-call"]
    assert [(pathlib.Path(row["record"]).parent.name, row["line"], row["result_line"]) for row in calls] == [("a", 1, 2)]
    call = calls[0]
    assert evidence.main(["--transcript", call["record"], "--detail", f"{call['record']}:{call['line']}"]) == 0
    assert any(row.get("input") == {"command": "broken"} for row in _rows(capsys))
    args[args.index("--since") + 1] = "2026-11-01T01:00:00Z"
    assert evidence.main(args) == 0
    assert not [row for row in _rows(capsys) if row["kind"] == "tool-call"]


@pytest.mark.parametrize("option", ["--scan-claude-projects", "--scan-codex-history"])
def test_scan_returns_every_failure_since_the_start(tmp_path: pathlib.Path, capsys, option: str):
    codex = option == "--scan-codex-history"
    for name, error in [("rollout-failed", True), ("rollout-succeeded", False)]:
        text = _codex_failure() if codex else "\n".join(json.dumps(entry) for entry in _entries(error))
        if codex and not error:
            text = text.replace("code 2", "code 0")
        (tmp_path / f"{name}.jsonl").write_text(text, encoding="utf-8")
    args = [option, str(tmp_path), "--tool-calls", "--since"]
    assert evidence.main([*args, "2026-11-01T00:00:00Z"]) == 0
    calls = [row for row in _rows(capsys) if row["kind"] == "tool-call"]
    assert [pathlib.Path(row["record"]).stem for row in calls] == ["rollout-failed"]
    assert evidence.main([*args, "2026-11-01T01:00:00Z"]) == 0
    assert not [row for row in _rows(capsys) if row["kind"] == "tool-call"]


def test_partial_main_and_prepare(tmp_path: pathlib.Path, capsys):
    path = tmp_path / "broken.jsonl"
    rows = _entries()
    original = json.dumps(rows[0]).encode() + b"\n{broken\n\xff\n[]\n\x00\n" + json.dumps(rows[1]).encode() + b"\n"
    path.write_bytes(original)
    assert evidence.main([str(path), "--tool-calls"]) == 0
    result = _rows(capsys)
    assert [row["line"] for row in result if row["kind"] == "record-gap"] == [2, 3, 4, 5]
    call = next(row for row in result if row["kind"] == "tool-call")
    assert call["result_line"] is None
    assert all(row["partial"] for row in result)
    assert evidence.main([str(path), "--context-at", "6", "--phrase", "broken"]) == 2
    context = _rows(capsys)
    assert not any(row["kind"] == "context-verdict" for row in context)
    assert [row["line"] for row in context if row["kind"] == "record-gap"] == [2, 3, 4, 5]
    work = tmp_path / "work"
    work.mkdir()
    assert prepare.main(["--transcript", str(path), "--work-dir", str(work), "--conversation-only"]) == 0
    result = _rows(capsys)[0]
    assert result["partial"]
    assert len(result["unconfirmed_scope"]) == 4
    assert path.read_bytes() == original


def _codex_failure():
    records = [
        {
            "type": "response_item",
            "timestamp": "2026-11-01T01:00:00Z",
            "payload": {"type": "function_call", "name": "exec_command", "call_id": "c", "arguments": '{"cmd":"broken"}'},
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-01T01:00:01Z",
            "payload": {"type": "function_call_output", "call_id": "c", "output": "Process exited with code 2\n失敗文言"},
        },
    ]
    return "\n".join(json.dumps(row) for row in records)


@pytest.mark.parametrize(
    ("operation", "archive"),
    [(op, move) for op in ("stat", "read_bytes", "_load_records_checked") for move in (True, False)]
    + [("both", True), ("neither", True), ("restore", True)],
)
def test_scan_codex_during_move(tmp_path: pathlib.Path, capsys, monkeypatch: pytest.MonkeyPatch, operation, archive):
    source = tmp_path / "sessions/2026/11/01/rollout-2026-11-01T01-00-00-12345678-1234-1234-1234-123456789abc.jsonl"
    source.parent.mkdir(parents=True)
    target = tmp_path / "archived_sessions" / source.name
    target.parent.mkdir()
    other = source.with_name("rollout-other.jsonl")
    for path in (source, other):
        path.write_text(_codex_failure(), encoding="utf-8")
    owner = session_evidence_failures if operation == "_load_records_checked" else pathlib.Path
    if operation == "restore":
        source.rename(target)
    method = "rglob" if operation in ("both", "neither", "restore") else operation
    original = getattr(owner, method)
    moved = False

    def interrupt(self, *args, **kwargs):
        nonlocal moved
        if method == "rglob":
            if operation == "restore":
                target.rename(source)
            else:
                source.rename(target)
            moved = True
            return iter([source, target, other] if operation == "both" else [other])
        if pathlib.Path(self) == source and not moved:
            moved = True
            if archive:
                source.rename(target)
            else:
                source.unlink()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, interrupt)
    args = ["--scan-codex-history", str(tmp_path), "--tool-calls", "--failure-fixed-string", "失敗文言"]
    assert evidence.main([*args, "--since", "2026-11-01", "--observation-boundary", "2026-11-02"]) == (0 if archive else 2)
    assert moved
    rows = _rows(capsys)
    calls = [row["record"] for row in rows if row["kind"] == "tool-call"]
    assert sorted(calls) == sorted([str(other), str(source if operation == "restore" else target)] if archive else [str(other)])
    assert [row["record"] for row in rows if row["kind"] == "unresolved-record"] == ([] if archive else [str(source)])
    assert rows[-1]["count"] == rows[-1]["candidate_record_count"] == len(calls)
    assert rows[-1]["partial"] is not archive


def test_scan_codex_and_persisted(tmp_path: pathlib.Path, capsys):
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "rollout.jsonl").write_text(_codex_failure(), encoding="utf-8")
    window = [
        "--tool-calls",
        "--failure-fixed-string",
        "失敗文言",
        "--since",
        "2026-11-01T00:00:00Z",
        "--observation-boundary",
        "2026-11-01T02:00:00Z",
    ]
    assert evidence.main(["--scan-codex-history", str(codex), *window]) == 0
    calls = [row for row in _rows(capsys) if row["kind"] == "tool-call"]
    assert [(row["line"], row["result_line"]) for row in calls] == [(1, 2)]
    claude = tmp_path / "claude"
    claude.mkdir()
    saved = tmp_path / "saved.txt"
    saved.write_text("Exit code 2\n失敗文言", encoding="utf-8")
    records = _entries()
    records[1]["message"]["content"][0]["content"] = f"<persisted-output>\nFull output saved to: {saved}\n</persisted-output>"
    records[1]["toolUseResult"] = {"stdout": "Exit code 2\n失敗文言", "persistedOutputPath": str(saved)}
    (claude / "session.jsonl").write_text("\n".join(json.dumps(row) for row in records), encoding="utf-8")
    assert evidence.main(["--scan-claude-projects", str(claude), *window]) == 0
    assert len([row for row in _rows(capsys) if row["kind"] == "tool-call"]) == 1


def test_failure_query_invalid_combinations(tmp_path: pathlib.Path, capsys):
    for args in [
        ["--failure-fixed-string", "x"],
        ["--tool-calls", "--failure-fixed-string="],
        ["--scan-claude-projects", str(tmp_path), "--tool-calls", "--failure-fixed-string", "x"],
        ["--scan-claude-projects", str(tmp_path), "--tool-calls", "--failure-fixed-string=", "--since", "2026-11-01"],
        ["--catalog-claude-project", str(tmp_path), "--tool-calls", "--failure-fixed-string", "x"],
    ]:
        assert evidence.main(args) == 2
        assert _rows(capsys)[0]["kind"] == "error"


@pytest.mark.parametrize("scan", [False, True])
def test_failure_filter_preserves_negative_classification(tmp_path: pathlib.Path, capsys, scan: bool):
    path = tmp_path / "rollout.jsonl"
    entries = []
    for call_id, command, output, exit_code in [
        ("empty", "rg -n -F needle /data/file", "", 1),
        ("error", "rg -n -F needle /data/file", "error: file missing", 1),
        ("file", "cat /data/file", "引用 exit_code error: file missing", 0),
    ]:
        entries.extend(
            [
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T01:00:00Z",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "call_id": call_id,
                        "arguments": json.dumps({"cmd": command}),
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-11-01T01:00:01Z",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps({"output": output, "exit_code": exit_code}),
                    },
                },
            ]
        )
    entries.append({"type": "event_msg", "payload": {"type": "agent_message", "message": "引用 exit_code error: file missing"}})
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    target = (
        ["--scan-codex-history", str(tmp_path), "--since", "2026-11-01", "--observation-boundary", "2026-11-02"]
        if scan
        else [str(path)]
    )
    assert evidence.main([*target, "--tool-calls", "--failure-fixed-string", "exit_code"]) == 0
    rows = _rows(capsys)
    assert [row["call_id"] for row in rows if row["kind"] == "tool-call"] == ["error"]
    summary = next(row for row in rows if row["kind"] == "tool-call-summary")
    assert summary["count"] == 1 and summary["by_tool"] == {"exec_command": 1}


def test_failure_filter_keeps_unresolved_and_since_summary(tmp_path: pathlib.Path, capsys):
    path = tmp_path / "parent.jsonl"
    entries = _entries()
    entries[0].pop("timestamp")
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    child = path.with_suffix("") / "subagents" / "agent-broken.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text("{broken", encoding="utf-8")
    args = [str(path), "--tool-calls", "--failure-fixed-string", "失敗文言", "--since", "2026-11-01"]
    assert evidence.main(args) == 0
    rows = _rows(capsys)
    assert next(row for row in rows if row["kind"] == "unresolved-record")["next_action"]
    summary = next(row for row in rows if row["kind"] == "tool-call-summary")
    assert summary["count"] == 0 and summary["missing_timestamps"] == 1
    assert summary["by_tool"] == {} and summary["by_record"] == {} and summary["by_role"] == {}
    assert (
        evidence.main(
            [
                "--scan-claude-projects",
                str(tmp_path),
                "--tool-calls",
                "--failure-fixed-string",
                "broken",
                "--since",
                "2026-11-01",
                "--observation-boundary",
                "2026-11-02",
            ]
        )
        == 2
    )
    assert next(row for row in _rows(capsys) if row["kind"] == "unresolved-record")["next_action"]


@pytest.mark.parametrize("damaged", [False, True])
def test_partial_detail_reads_original_once(tmp_path: pathlib.Path, capsys, monkeypatch: pytest.MonkeyPatch, damaged: bool):
    path = tmp_path / "record.jsonl"
    lines = [json.dumps(entry) for entry in _entries()]
    lines.insert(1, "{" if damaged else "")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    reads = 0
    original = pathlib.Path.open

    def count_reads(self, *args, **kwargs):
        nonlocal reads
        if self == path:
            reads += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", count_reads)
    assert evidence.main([str(path), "--detail", "3", "--detail", "1"]) == 0
    events = _rows(capsys)
    assert [event["line"] for event in events if event["kind"] == "detail"] == [3, 1]
    assert any(event["kind"] == "record-gap" for event in events) == damaged
    assert reads == 1


@pytest.mark.parametrize("ensure_ascii", [False, True])
def test_scan_parses_only_records_that_can_match(
    tmp_path: pathlib.Path, capsys, monkeypatch: pytest.MonkeyPatch, ensure_ascii: bool
) -> None:
    since = datetime.datetime(2026, 11, 1, microsecond=500_000, tzinfo=datetime.UTC)
    for name, text, modified in (
        ("matched", '失敗文言の"引用"\nExit code 2', None),
        ("other", 'ほかの"理由"\nExit code 2', None),
        ("finished", '失敗文言の"引用"', since.timestamp() - 60),
        ("boundary", '失敗文言の"引用"', since.timestamp() - 0.01),
    ):
        entries = _entries()
        entries[1]["message"]["content"][0]["content"] = text
        path = tmp_path / f"{name}.jsonl"
        path.write_text("\n".join(json.dumps(entry, ensure_ascii=ensure_ascii) for entry in entries), encoding="utf-8")
        if modified is not None:
            os.utime(path, (modified, modified))
    parsed = []
    load = session_evidence_failures._load_records_checked

    def counted(path: str):
        parsed.append(pathlib.Path(path).stem)
        return load(path)

    monkeypatch.setattr(session_evidence_failures, "_load_records_checked", counted)
    args = ["--scan-claude-projects", str(tmp_path), "--tool-calls", "--failure-fixed-string", '失敗文言の"引用"']
    window = ["--since", since.isoformat(), "--observation-boundary", "2026-11-01T02:00:00Z"]
    assert evidence.main([*args, *window]) == 0
    assert parsed == ["boundary", "matched"]
    calls = [row for row in _rows(capsys) if row["kind"] == "tool-call"]
    assert [pathlib.Path(row["record"]).stem for row in calls] == ["boundary", "matched"]

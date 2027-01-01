"""行の形は、Claude Code 2.1.357が代役のMessages APIの下で書いた記録から、使う欄だけを残した。
pyfltr: allow-comment(外部制約)
"""

import datetime
import json
import pathlib
import re
import typing
import zlib

import pytest

from agent_toolkit._agents_server import commands, logs_export
from agent_toolkit._atk.completion_correction import claim_unresolved_correction_hold
from agent_toolkit._atk.managed_temp.creation import resolve_session_temp
from agent_toolkit._atk.run_script import registered_script_path
from agent_toolkit._atk.serve.process_loop_transcript import read_page
from agent_toolkit._atk.serve.sessions_models import build_detail
from agent_toolkit._atk.session_record_format import is_question_tool, parse_records, record_events
from agent_toolkit._common import host_homes, payg_ledgers, record_rows, session_cost, session_cost_records, session_cost_slim
from agent_toolkit._common.correction_evidence import latest_turn, source_lines_match
from agent_toolkit._common.session_record_data import _load_records_checked
from agent_toolkit._common.transcript import read_transcript_entries
from agent_toolkit._testing import session_tree
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(registered_script_path("session-review-evidence").parent):
    import session_evidence_calls as calls
    import session_evidence_extract as extraction

_SESSION = "913585cd-d81f-4870-ba35-0b89834c7f58"

type _Row = dict[str, typing.Any]


def _message(role: str, identifier: str, content: object, **extra: object) -> _Row:
    return {
        "type": role,
        "uuid": identifier,
        "sessionId": _SESSION,
        "timestamp": "2026-12-23T20:28:03.541Z",
        "message": {"role": role, "content": content},
        **extra,
    }


_HUMAN = {"origin": {"kind": "human"}}
_KEPT = [
    _message("assistant", "text", [{"type": "text", "text": "調べる"}]),
    _message("assistant", "call", [{"type": "tool_use", "id": "toolu_0", "name": "Bash", "input": {}}]),
    _message("user", "result", [{"type": "tool_result", "tool_use_id": "toolu_0", "content": "結果"}]),
    _message("user", "input", "そこは違う", **_HUMAN),
]
_AFTER = [
    {"type": "system", "subtype": "compact_boundary", "uuid": "boundary", "sessionId": _SESSION},
    *({**row, "uuid": f"copy-{row['uuid']}", "copyOf": row["uuid"]} for row in _KEPT),
]
_ANSWER = _message("assistant", "answer", [{"type": "text", "text": "分類: 是正"}])
_RECORD = [_message("user", "first", "依頼", **_HUMAN), *_KEPT, *_AFTER, _ANSWER]
_ONCE = ["調べる", "Bash", "結果", "そこは違う"]


def _write(path: pathlib.Path, rows: list[_Row]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows), encoding="utf-8"
    )
    return path


def _response(identifier: str, message_id: str, tokens: int, text: str = "調べる") -> _Row:
    usage = {"input_tokens": tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 5}
    row = _message("assistant", identifier, [{"type": "text", "text": text}])
    return {**row, "message": {**row["message"], "id": message_id, "model": "claude-opus-4-5", "usage": usage}}


def _line(row: _Row) -> bytes:
    return json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()


def _damaged_claude() -> bytes:
    """実際の記録で観測した破損を1つの会話へ集めた見本。 pyfltr: allow-comment(外部制約)"""
    answer = _line(_response("resumed", "msg_1", 10, "続きを書く"))
    side = {**_message("user", "side", "子への依頼"), "isSidechain": True}
    return b"\n".join(
        [
            _line(_RECORD[0]),
            _line(_response("text", "msg_0", 10)),
            *map(_line, _KEPT[1:]),
            *map(_line, _AFTER),
            answer[:60],
            b"\0" * 512,
            b"\0" * 64 + b'"tail"}]}}',
            answer[: answer.index("続き".encode()) + 4] + answer,
            _line(_response("emoji", "msg_2", 10, "切れた")).replace("切れた".encode(), "切れた".encode() + b"\\ud83d"),
            _line(_response("bytes", "msg_3", 10, "化けた")).replace("化けた".encode(), "化けた".encode() + b"\xff"),
            _line(side),
            _line(_ANSWER),
            answer[:40],
        ]
    )


_CLAUDE_USER = ["依頼", "そこは違う"]
_CLAUDE_ANSWERS = ["調べる", "続きを書く", "切れた\ufffd", "化けた\ufffd", "分類: 是正"]


def _codex(ordinal: int, kind: str, payload: _Row) -> bytes:
    return _line({"timestamp": f"2026-12-23T20:28:{ordinal:02}.000Z", "ordinal": ordinal, "type": kind, "payload": payload})


def _codex_message(ordinal: int, role: str, text: str) -> bytes:
    content = [{"type": "input_text" if role == "user" else "output_text", "text": text}]
    return _codex(ordinal, "response_item", {"type": "message", "role": role, "content": content})


def _codex_usage(ordinal: int) -> bytes:
    usage = {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5, "total_tokens": 15 * ordinal}
    info = {"last_token_usage": usage, "total_token_usage": usage}
    return _codex(ordinal, "event_msg", {"type": "token_count", "info": info})


def _damaged_codex() -> bytes:
    answer = _codex_message(7, "assistant", "続きを書く")
    call = {"call_id": "call_0", "name": "exec_command", "arguments": "{}"}
    return b"\n".join(
        [
            _codex(1, "session_meta", {"id": _SESSION, "timestamp": "2026-12-23T20:28:01.000Z", "cwd": "/work"}),
            _codex(2, "turn_context", {"model": "gpt-5.6-sol", "turn_id": "turn_0"}),
            _codex_message(3, "user", "依頼"),
            _codex(4, "response_item", {"type": "function_call", **call}),
            _codex(5, "response_item", {"type": "function_call_output", "call_id": "call_0", "output": "結果"}),
            _codex_usage(6),
            answer[: answer.index("続き".encode()) + 4],
            answer,
            b"\0" * 512 + b"AUKfgHHqcc88",
            _codex_message(8, "user", "そこは違う"),
            b'{"timestamp":"2026-12-23T20:28:09.000Z","ordinal":9,"type":"resp',
            _codex_message(10, "assistant", "切れた").replace("切れた".encode(), "切れた".encode() + b"\\ud83d"),
            _codex_usage(11),
        ]
    )


_CODEX_ANSWERS = ["続きを書く", "切れた\ufffd"]
_SAMPLES = {
    "claude": (_damaged_claude, _CLAUDE_USER, _CLAUDE_ANSWERS, 4),
    "codex": (_damaged_codex, _CLAUDE_USER, _CODEX_ANSWERS, 2),
    "codex-archived": (_damaged_codex, _CLAUDE_USER, _CODEX_ANSWERS, 2),
}


def _place(name: str, data: bytes) -> pathlib.Path:
    path = {
        "claude": host_homes.claude_config_dir() / "projects" / "-work" / f"{_SESSION}.jsonl",
        "codex": host_homes.codex_home() / f"sessions/2026/12/23/rollout-2026-12-23T20-28-01-{_SESSION}.jsonl",
        "codex-archived": host_homes.codex_home() / f"archived_sessions/rollout-2026-12-23T20-28-01-{_SESSION}.jsonl",
    }[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _supervisor(tmp_path: pathlib.Path) -> pathlib.Path:
    supervisor = tmp_path / "supervisor"
    supervisor.mkdir()
    state = {"orchestrators": [{"generation": 1, "session_id": _SESSION}]}
    (supervisor / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return supervisor


@pytest.mark.parametrize("name", _SAMPLES)
def test_every_surface_reads_the_same_conversation(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    sample, users, answers, responses = _SAMPLES[name]
    engine = name.partition("-")[0]
    path = _place(name, sample())
    kinds = {"user", "assistant"}
    utterances = {*(("user", text) for text in users), *(("assistant", text) for text in answers)}

    records, _ = parse_records(path.read_bytes())
    detail = build_detail(engine, records, broken_lines=0, subagents=None, subagents_unavailable=False)
    shown = [(event["kind"], event["text"] or event["name"]) for event in detail["events"]]
    assert sorted(item for item in shown if item[0] in {"user", "assistant"}) == sorted(utterances)
    assert [kind for kind, _ in shown if kind.startswith("tool")] == ["tool_call", "tool_result"]

    claude_home, codex_home = host_homes.claude_config_dir(), host_homes.codex_home()
    page = read_page(_supervisor(tmp_path), before=None, limit=99, claude_home=claude_home, codex_home=codex_home)
    assert sorted((event["kind"], event["text"]) for event in page.events) == sorted(utterances)

    assert commands._show_logs(_SESSION, follow=False, view=logs_export.TextView(verbose=True)) == 0
    logged = [line.partition("] ")[2] for line in capsys.readouterr().out.split("\n\n")]
    assert sorted(line for line in logged if line.startswith(("user: ", "assistant: "))) == sorted(
        f"{kind}: {text}" for kind, text in utterances
    )
    assert [line.partition(":")[0] for line in logged if line.startswith("tool")] == ["tool_call", "tool_result"]

    review = [(event["kind"], event.get("text")) for event in extraction.load_and_extract(str(path))]
    assert sorted(text or "" for kind, text in review if kind in {"user", "assistant", "final-result"}) == sorted(
        text for _, text in utterances
    )
    assert len(calls._record_tool_calls(_load_records_checked(str(path)).records or [])) == 1

    entries, complete = payg_ledgers.read_record(path)
    assert complete is False
    assert sum(bool(price.usd) for price in session_cost.response_prices(engine, entries)) == responses

    hook_events = record_events(engine, read_transcript_entries(str(path)))
    assert sorted((event.kind, event.text or "") for event in hook_events if event.kind in kinds) == sorted(utterances)


def _agy(step: int, kind: str, **fields: object) -> _Row:
    """Antigravity CLIの`transcript_full.jsonl`の行。時刻は`created_at`だけが持つ。 pyfltr: allow-comment(外部制約)"""
    source = "USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"
    created = f"2026-12-23T20:28:{step:02}Z"
    return {"step_index": step, "source": source, "type": kind, "status": "DONE", "created_at": created, **fields}


_AGY_USAGE = {"model": "gemini-4-neon-medium", "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 1000}
_AGY_QUESTION = {"name": "ask_question", "args": {"questions": json.dumps([{"question": "範囲は？", "options": ["全体"]}])}}
_AGY_RECORD = [
    _agy(0, "USER_INPUT", content="<USER_REQUEST>\n依頼\n</USER_REQUEST>"),
    _agy(1, "PLANNER_RESPONSE", tool_calls=[_AGY_QUESTION], **_AGY_USAGE),
    _agy(2, "GENERIC", content="A1: 全体"),
    _agy(3, "PLANNER_RESPONSE", content="了解した", **_AGY_USAGE),
]


def _agy_path() -> pathlib.Path:
    return pathlib.Path.home() / ".gemini/antigravity-cli/brain" / _SESSION / ".system_generated/logs/transcript_full.jsonl"


def test_native_antigravity_record_keeps_time_question_and_line() -> None:
    path = _write(_agy_path(), _AGY_RECORD)
    entries, _ = payg_ledgers.read_record(path)
    prices = list(session_cost.response_prices("gemini", entries))
    assert [price.moment for price in prices] == [
        datetime.datetime(2026, 12, 23, 20, 28, second, tzinfo=datetime.UTC) for second in (1, 3)
    ]
    charges = payg_ledgers.session_charges("gemini", {_SESSION}, *_PERIOD)[_SESSION]
    assert charges.complete and len(charges.amounts) == 2
    assert sum(usd for _, usd in charges.amounts.values()) == pytest.approx(sum(price.usd or 0 for price in prices))

    records, _ = parse_records(path.read_bytes(), include_positions=True)
    shown = [event.to_json() for event in record_events("agy", records)]
    assert [(event["kind"], event["line"], event["ordinal"]) for event in shown] == [
        ("user", 1, 0),
        ("tool_call", 2, 0),
        ("tool_result", 3, 0),
        ("assistant", 4, 0),
    ]
    assert [is_question_tool(event["name"]) for event in shown if event["kind"] == "tool_call"] == [True]


def test_streamed_antigravity_response_uses_the_outer_model_and_time() -> None:
    usage = {key: value for key, value in _AGY_USAGE.items() if key != "model"}
    body = {"step_index": 1, "step_type": "agent_response", "state": "DONE", "usage": usage}
    row = {"event": "step_update", "model": _AGY_USAGE["model"], "created_at": "2026-12-23T20:28:01Z", "step_update": body}
    path = _write(_agy_path(), [row])
    charges = payg_ledgers.session_charges("gemini", {_SESSION}, *_PERIOD)[_SESSION]
    assert charges.complete and len(charges.amounts) == 1
    (price,) = session_cost.response_prices("gemini", payg_ledgers.read_record(path)[0])
    assert price.model == _AGY_USAGE["model"] and price.usd


def _files_naming(pattern: re.Pattern[str]) -> set[str]:
    root = pathlib.Path(__file__).resolve().parents[1]
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if not path.name.endswith("_test.py")
        and "_testing" not in path.parts
        and ".venv" not in path.parts
        and pattern.search(path.read_text(encoding="utf-8"))
    }


def test_raw_record_fields_are_read_only_through_the_entry() -> None:
    fields = [
        value for name, value in vars(record_rows).items() if name.isupper() and isinstance(value, str) and name[0] != "_"
    ]
    assert {"isSidechain", "copyOf", "response_item"} <= set(fields)
    found = _files_naming(re.compile("|".join((*fields, "split_joined_line"))))
    assert found == {"agent_toolkit/_common/record_rows.py"}


def test_operation_kinds_are_read_only_through_the_typed_reader() -> None:
    kinds = "(?:function|custom_tool)_call(?:_output)?|token_count|item_completed"
    assert _files_naming(re.compile(f"[\"'](?:{kinds})[\"']")) == {"agent_toolkit/_common/record_operations.py"}


def test_process_loop_page_shows_kept_rows_once(tmp_path: pathlib.Path) -> None:
    supervisor = tmp_path / "supervisor"
    supervisor.mkdir()
    (supervisor / "state.json").write_text(
        json.dumps({"orchestrators": [{"generation": 1, "session_id": _SESSION}]}), encoding="utf-8"
    )
    record = tmp_path / "claude" / "projects" / "-loop" / f"{_SESSION}.jsonl"

    def texts() -> list[str]:
        page = read_page(supervisor, before=None, limit=200, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
        return [event["text"] for event in page.events]

    _write(record, _RECORD)
    assert texts() == ["依頼", "調べる", "そこは違う", "分類: 是正"]
    _write(record, [*_AFTER, _ANSWER])
    assert texts() == ["調べる", "そこは違う", "分類: 是正"]


def test_followed_log_shows_kept_rows_once(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    before = len(_RECORD) - len(_AFTER) - 1
    record = _write(host_homes.claude_config_dir() / "projects" / "-log" / f"{_SESSION}.jsonl", _RECORD[:before])
    waits = 0

    def append(_seconds: float) -> None:
        nonlocal waits
        waits += 1
        if waits > 1:
            raise KeyboardInterrupt
        _write(record, _RECORD)

    monkeypatch.setattr(commands.time, "sleep", append)
    assert commands._show_logs(_SESSION, follow=True, view=logs_export.TextView()) == 0
    assert capsys.readouterr().out.count("そこは違う") == 1


@pytest.mark.parametrize(("rows", "lines"), [(_RECORD, {5, 10}), ([*_AFTER, _ANSWER], {5})], ids=["same-conversation", "fork"])
def test_correction_matches_its_original_and_rewritten_line(tmp_path: pathlib.Path, rows: list[_Row], lines: set[int]) -> None:
    path = str(_write(tmp_path / "record.jsonl", rows))
    turn = latest_turn(path)
    assert turn is not None
    prompt, entries, identifier = turn
    assert prompt == "そこは違う" and identifier is not None
    assert [entry for entry in entries if "copyOf" in entry] == []
    assert source_lines_match(path, identifier, lines) is True
    assert source_lines_match(path, identifier, {1}) is False


@pytest.mark.parametrize("line", [5, 10], ids=["original", "rewritten"])
def test_unresolved_correction_holds_completion_once_across_compaction(tmp_path: pathlib.Path, line: int) -> None:
    directory = resolve_session_temp(_SESSION)
    origin = directory / "correction.md"
    origin.write_text(f"出所: claude:{_SESSION}:{line}\n", encoding="utf-8")
    (directory / "work-contract.md").write_text(f"## 完遂事項\n\n- 未処理の是正: 直す（{origin}）\n", encoding="utf-8")
    path = tmp_path / "record.jsonl"
    _write(path, _RECORD)
    assert claim_unresolved_correction_hold(_SESSION, str(path)) is True
    assert claim_unresolved_correction_hold(_SESSION, str(path)) is False


def _without_usage(row: _Row) -> _Row:
    return {**row, "message": {**row["message"], "usage": dict.fromkeys(row["message"]["usage"], 0)}}


_SPLIT_RESPONSE = [_response("text", "msg_0", 99_000), _response("call", "msg_0", 99_000)]
_REWRITTEN = [{**_without_usage(row), "uuid": f"copy-{row['uuid']}", "copyOf": row["uuid"]} for row in _SPLIT_RESPONSE]
_NEXT_RESPONSE = _response("answer", "msg_1", 3_000)
_EXPECTED_USD = pytest.approx((102_000 * 5 + 10 * 25) / 1_000_000)
_PERIOD = (datetime.datetime(2026, 12, 20, tzinfo=datetime.UTC), datetime.datetime(2026, 12, 27, tzinfo=datetime.UTC))


def _slim_cost(path: pathlib.Path, directory: pathlib.Path) -> session_cost.FamilyCost:
    records = session_cost_slim.SlimRecordStore(directory).records(str(path))
    assert records is not None
    entries = [record.entry for record in records]
    return session_cost_records.estimate_detail_family("claude", path, entries, include_descendants=False).cost


def _itemized_usd(path: pathlib.Path) -> float:
    prices = session_cost.response_prices("claude", payg_ledgers.read_record(path)[0])
    return sum(price.usd or 0.0 for price in prices)


@pytest.mark.parametrize("cost_state", ["none", "before-compaction", "end"])
def test_rewritten_responses_do_not_erase_their_cost(tmp_path: pathlib.Path, cost_state: str) -> None:
    state = session_tree.cost_state(0.7, "2026-12-23T20:28:00Z")
    before = [*_SPLIT_RESPONSE, *([state] if cost_state == "before-compaction" else [])]
    after = [_NEXT_RESPONSE, *([state] if cost_state == "end" else [])]
    projects = host_homes.claude_config_dir() / "projects" / "-cost"
    plain = _write(tmp_path / "plain.jsonl", [*before, *after])
    record = _write(projects / f"{_SESSION}.jsonl", [*before, _AFTER[0], *_REWRITTEN, *after])

    slim = _slim_cost(record, tmp_path / "slim")
    assert slim == _slim_cost(plain, tmp_path / "slim")
    assert (
        slim["known_usd"]
        == {
            "none": _EXPECTED_USD,
            "before-compaction": pytest.approx(0.7 + (3_000 * 5 + 5 * 25) / 1_000_000),
            "end": 0.7,
        }[cost_state]
    )
    assert _itemized_usd(record) == _itemized_usd(plain) == _EXPECTED_USD
    charges = payg_ledgers.session_charges("claude", {_SESSION}, *_PERIOD)[_SESSION]
    assert charges.complete and sum(usd for _, usd in charges.amounts.values()) == _EXPECTED_USD


def test_fork_does_not_count_rewritten_responses(tmp_path: pathlib.Path) -> None:
    fork = _write(tmp_path / "fork.jsonl", [_AFTER[0], *_REWRITTEN, _NEXT_RESPONSE])
    entries, _ = payg_ledgers.read_record(fork)
    assert [price.identity for price in session_cost.response_prices("claude", entries)] == [("response", "msg_1")]


def test_slim_record_saved_by_older_version_is_rebuilt(tmp_path: pathlib.Path) -> None:
    record = _write(tmp_path / "record.jsonl", [*_SPLIT_RESPONSE, _AFTER[0], *_REWRITTEN, _NEXT_RESPONSE])
    directory = tmp_path / "slim"
    _slim_cost(record, directory)
    (saved,) = directory.iterdir()
    payload = json.loads(zlib.decompress(saved.read_bytes()))
    for _, entry in payload["entries"]:
        entry.pop("copyOf", None)
    saved.write_bytes(zlib.compress(json.dumps({**payload, "version": 1}).encode()))
    assert _slim_cost(record, directory)["known_usd"] == _EXPECTED_USD

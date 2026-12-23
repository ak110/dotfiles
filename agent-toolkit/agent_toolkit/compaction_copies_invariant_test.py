"""圧縮で書き直された行を、会話の記録を読むどの経路でも2回と数えないことを確かめる。

行の形は、Claude Code 2.1.357が代役のMessages APIの下で書いた記録から、使う欄だけを残した。

pyfltr: allow-comment
"""

import datetime
import json
import pathlib
import typing
import zlib

import pytest

from agent_toolkit._agents_server import commands
from agent_toolkit._atk.completion_correction import claim_unresolved_correction_hold
from agent_toolkit._atk.managed_temp.creation import resolve_session_temp
from agent_toolkit._atk.serve.process_loop_transcript import read_page
from agent_toolkit._atk.session_record_format import claude_events, parse_records, parsed_records
from agent_toolkit._common import host_homes, payg_budget, payg_ledgers, session_cost, session_cost_records, session_cost_slim
from agent_toolkit._common.correction_evidence import latest_turn, source_lines_match
from agent_toolkit._common.session_record_data import _load_records_checked
from agent_toolkit._common.transcript import read_transcript_entries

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


def _bodies(rows: typing.Iterable[_Row]) -> list[str | None]:
    return [event.text or event.name for event in claude_events(rows)[0] if event.kind != "compact_boundary"]


_READERS: dict[str, typing.Callable[[pathlib.Path], typing.Iterable[_Row]]] = {
    "digest": lambda path: [record.entry for record in _load_records_checked(str(path)).records or []],
    "digest-partial": lambda path: [
        record.entry for record in _load_records_checked(str(path), allow_partial_records=True).records or []
    ],
    "serve-and-logs": lambda path: parse_records(path.read_text(encoding="utf-8"))[0],
    "stream": parsed_records,
    "hooks": lambda path: read_transcript_entries(str(path)),
}


@pytest.mark.parametrize("read", _READERS.values(), ids=_READERS)
def test_kept_rows_are_read_once(tmp_path: pathlib.Path, read: typing.Callable[[pathlib.Path], typing.Iterable[_Row]]) -> None:
    resent = _message("user", "resent", "そこは違う", **_HUMAN)
    record = _write(tmp_path / "record.jsonl", [*_RECORD, resent])
    assert _bodies(read(record)) == ["依頼", *_ONCE, "分類: 是正", "そこは違う"]

    # 会話を分岐した記録は圧縮の境界から始まり、元の行を含まない。  pyfltr: allow-comment
    fork = _write(tmp_path / "fork.jsonl", [*_AFTER, _ANSWER])
    assert _bodies(read(fork)) == [*_ONCE, "分類: 是正"]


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
    assert commands._show_logs(_SESSION, follow=True, verbose=False, since=None) == 0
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


def _response(identifier: str, message_id: str, tokens: int) -> _Row:
    usage = {"input_tokens": tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 5}
    row = _message("assistant", identifier, [{"type": "text", "text": "調べる"}])
    return {**row, "message": {**row["message"], "id": message_id, "model": "claude-opus-4-5", "usage": usage}}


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
    return session_cost_records.estimate_detail_cost("claude", path, entries, include_descendants=False)


def _itemized_usd(path: pathlib.Path) -> float:
    entries, complete = payg_ledgers.read_record(path)
    assert complete
    record = session_cost.CostRecord(_SESSION, "claude", entries)
    ledger = session_cost.weekly_record_ledger(record, *_PERIOD, itemize_untimed=True)
    assert not ledger.unseparated
    return sum(amount for _, amount in ledger.charges.values())


@pytest.mark.parametrize("cost_state", ["none", "before-compaction", "end"])
def test_rewritten_responses_do_not_erase_their_cost(tmp_path: pathlib.Path, cost_state: str) -> None:
    state = {"type": "cost-state", "totalCostUSD": 0.7}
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
    charges = payg_budget.session_charges_usd("claude", _SESSION, *_PERIOD)
    assert charges is not None and sum(charges.values()) == _EXPECTED_USD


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

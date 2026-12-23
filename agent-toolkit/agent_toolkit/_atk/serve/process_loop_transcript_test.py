import datetime
import json
import os
import pathlib
import typing

import pytest
import quart

from agent_toolkit._atk.serve import process_loop_transcript, shell_routes
from agent_toolkit._atk.serve.process_loop_transcript import Cursor, read_page
from agent_toolkit._common import agents_db
from agent_toolkit._testing.serve_sessions_support import _context

_CLAUDE = ("11111111-0000-4000-8000-000000000001", "11111111-0000-4000-8000-000000000003")
_CODEX = "22222222-0000-4000-8000-000000000002"


def _claude_lines(prefix: str, count: int) -> list[dict[str, typing.Any]]:
    lines: list[dict[str, typing.Any]] = []
    for index in range(count):
        lines.append({"type": "user", "timestamp": "2026-12-06T00:00:00Z", "message": {"content": f"{prefix}-起こし{index}"}})
        lines.append(
            {
                "type": "assistant",
                "timestamp": "2026-12-06T00:00:01Z",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "考え"},
                        {"type": "tool_use", "id": f"t{index}", "name": "Bash", "input": {"command": "ls"}},
                    ]
                },
            }
        )
        lines.append(
            {
                "type": "user",
                "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{index}", "content": "x" * 300}]},
            }
        )
        lines.append(
            {
                "type": "assistant",
                "timestamp": "2026-12-06T00:00:02Z",
                "message": {"content": [{"type": "text", "text": f"{prefix}-応答{index}"}]},
            }
        )
    return lines


def _codex_lines(prefix: str, count: int) -> list[dict[str, typing.Any]]:
    lines: list[dict[str, typing.Any]] = [{"type": "session_meta", "payload": {"id": _CODEX}}]
    for index in range(count):
        lines.append(
            {
                "type": "response_item",
                "timestamp": "2026-12-06T01:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"{prefix}-起こし{index}"}],
                },
            }
        )
        lines.append(
            {
                "type": "response_item",
                "payload": {"type": "function_call", "name": "exec", "arguments": "{}", "call_id": f"c{index}"},
            }
        )
        lines.append(
            {
                "type": "response_item",
                "timestamp": "2026-12-06T01:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"{prefix}-応答{index}"}],
                },
            }
        )
    return lines


def _write(path: pathlib.Path, lines: list[dict[str, typing.Any]], tail: str = "") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines) + tail, encoding="utf-8")
    return path


def _setup(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """3世代（Claude、Codex、Claude）のオーケストレーターの記録を作る。  pyfltr: allow-comment

    スーパーバイザーの記録の場所と最新の記録を返す。
    """
    supervisor = tmp_path / "supervisor"
    supervisor.mkdir()
    history = [(1, _CLAUDE[0]), (2, _CODEX), (3, _CLAUDE[1])]
    orchestrators = [
        {"generation": number, "session_id": session, "started_at": 0, "reason": "起動", "predecessor": None}
        for number, session in history
    ]
    (supervisor / "state.json").write_text(
        json.dumps({"supervisor_id": "supervisor", "orchestrators": orchestrators}), encoding="utf-8"
    )
    _write(tmp_path / "claude" / "projects" / "-orch" / f"{_CLAUDE[0]}.jsonl", _claude_lines("g1", 5))
    _write(
        tmp_path / "codex" / "sessions" / "2026" / "12" / "06" / f"rollout-2026-12-06T01-00-00-{_CODEX}.jsonl",
        _codex_lines("g2", 4),
    )
    latest = _write(tmp_path / "claude" / "projects" / "-orch" / f"{_CLAUDE[1]}.jsonl", _claude_lines("g3", 6))
    return supervisor, latest


def _expected() -> list[str]:
    return [
        f"g{generation}-{kind}{index}"
        for generation, count in ((1, 5), (2, 4), (3, 6))
        for index in range(count)
        for kind in ("起こし", "応答")
    ]


def _read_all(supervisor: pathlib.Path, tmp_path: pathlib.Path, limit: int) -> tuple[list[str], list[Cursor | None]]:
    texts: list[str] = []
    cursors: list[Cursor | None] = []
    before: Cursor | None = None
    while True:
        page = read_page(supervisor, before=before, limit=limit, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")
        texts = [event["text"] for event in page.events] + texts
        cursors.append(page.before)
        if page.before is None:
            return texts, cursors
        before = Cursor.parse(str(page.before))


@pytest.mark.parametrize("chunk", [64, 1 << 20])
@pytest.mark.parametrize("limit", [1, 3, 7, 200])
def test_pages_join_generations_in_time_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, limit: int, chunk: int
) -> None:
    monkeypatch.setattr(process_loop_transcript, "CHUNK_BYTES", chunk)
    supervisor, _ = _setup(tmp_path)

    texts, cursors = _read_all(supervisor, tmp_path, limit)

    assert texts == _expected()
    assert cursors[-1] is None
    assert all(cursor is not None for cursor in cursors[:-1])


@pytest.mark.parametrize("limit", [1, 3, 200])
def test_pages_include_every_conversation_of_a_runner_agent(tmp_path: pathlib.Path, limit: int) -> None:
    """担当のIDで記録された世代でも、交代の前の会話から順に読める。  pyfltr: allow-comment"""
    _setup(tmp_path)
    supervisor = tmp_path / "state" / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    columns = {
        "owner_root": "supervisor",
        "owner_writer": "root.json",
        "cwd": "/",
        "plugin_root": "/",
        "launcher": "supervisor",
    }
    with agents_db.connect(tmp_path / "state") as connection:
        agent_id = agents_db.adopt(connection, _CLAUDE[0], caller={}, resume={}, row={"turn_seq": 1}, **columns)
        connection.execute("INSERT INTO conversations(conv_id, agent_id) VALUES(?,?)", (_CODEX, agent_id))
    rows = [{"generation": 1, "session_id": agent_id}, {"generation": 2, "session_id": _CLAUDE[1]}]
    (supervisor / "state.json").write_text(json.dumps({"orchestrators": rows}), encoding="utf-8")
    for age, path in enumerate(reversed([*tmp_path.glob("*/projects/*/*1.jsonl"), *tmp_path.glob("codex/**/*.jsonl")])):
        os.utime(path, (1000 - age, 1000 - age))

    assert _read_all(supervisor, tmp_path, limit)[0] == _expected()


def test_first_page_is_newest_and_skips_partial_line(tmp_path: pathlib.Path) -> None:
    supervisor, latest = _setup(tmp_path)
    with latest.open("a", encoding="utf-8") as stream:
        stream.write('{"type":"assistant","message":{"content":[{"type":"text","text":"書きかけ')

    page = read_page(supervisor, before=None, limit=3, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")

    assert [event["text"] for event in page.events] == ["g3-応答4", "g3-起こし5", "g3-応答5"]
    assert page.events[0]["kind"] == "assistant"
    assert page.before is not None and page.before.generation == 3


def test_cursor_keeps_pointing_at_same_utterances_after_append(tmp_path: pathlib.Path) -> None:
    supervisor, latest = _setup(tmp_path)
    homes: dict[str, typing.Any] = {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}
    first = read_page(supervisor, before=None, limit=4, **homes)
    with latest.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in _claude_lines("追記", 3)))

    older = read_page(supervisor, before=first.before, limit=4, **homes)
    newest = read_page(supervisor, before=None, limit=2, **homes)

    assert [event["text"] for event in older.events] == ["g3-起こし2", "g3-応答2", "g3-起こし3", "g3-応答3"]
    assert [event["text"] for event in newest.events] == ["追記-起こし2", "追記-応答2"]


def _counted_lines(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    parsed: list[bytes] = []
    original = vars(process_loop_transcript)["_utterances"]

    def counting(engine: str, line: bytes, path: pathlib.Path, offset: int) -> list[dict[str, typing.Any]]:
        parsed.append(line.rstrip(b"\n"))
        return original(engine, line, path, offset)

    monkeypatch.setattr(process_loop_transcript, "_utterances", counting)
    return parsed


@pytest.mark.parametrize("chunk", [64, 1 << 20])
def test_reading_after_a_known_utterance_does_not_reread_older_records(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, chunk: int
) -> None:
    """記録に変化がなければ最後の1行だけ、追記があればその分だけを読む。  pyfltr: allow-comment"""
    monkeypatch.setattr(process_loop_transcript, "CHUNK_BYTES", chunk)
    supervisor, latest = _setup(tmp_path)
    homes: dict[str, typing.Any] = {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}
    last = read_page(supervisor, before=None, limit=500, **homes).events[-1]["position"]
    parsed = _counted_lines(monkeypatch)

    unchanged = read_page(supervisor, before=None, limit=500, after=last, **homes)

    assert [event["position"] for event in unchanged.events] == [last]
    assert len(set(parsed)) == 1

    parsed.clear()
    with latest.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in _claude_lines("追記", 1)))
    appended = read_page(supervisor, before=None, limit=500, after=last, **homes)

    assert [event["text"] for event in appended.events] == ["g3-応答5", "追記-起こし0", "追記-応答0"]
    assert len(set(parsed)) == 5


def test_reading_after_an_older_generation_returns_every_newer_utterance(tmp_path: pathlib.Path) -> None:
    supervisor, _ = _setup(tmp_path)
    homes: dict[str, typing.Any] = {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}
    events = read_page(supervisor, before=None, limit=500, **homes).events
    index = next(number for number, event in enumerate(events) if event["text"] == "g1-応答3")

    page = read_page(supervisor, before=None, limit=500, after=events[index]["position"], **homes)

    assert page.events == events[index:]


@pytest.mark.parametrize("after", [(3, 7, 0), (3, 0, 5), (3, 1 << 30, 0), (9, 0, 0)])
def test_reading_after_a_position_that_no_longer_exists_reads_everything(
    tmp_path: pathlib.Path, after: tuple[int, int, int]
) -> None:
    """スーパーバイザーの記録が作り直された後に、前の内容を残さない。  pyfltr: allow-comment"""
    supervisor, _ = _setup(tmp_path)
    homes: dict[str, typing.Any] = {"claude_home": tmp_path / "claude", "codex_home": tmp_path / "codex"}

    page = read_page(supervisor, before=None, limit=500, after=after, **homes)

    assert [event["text"] for event in page.events] == _expected()


@pytest.mark.parametrize("tool_id", ["toolu_1", "repl_1"])
def test_send_to_user_report_is_shown_as_assistant_utterance_in_time_order(tmp_path: pathlib.Path, tool_id: str) -> None:
    supervisor, latest = _setup(tmp_path)
    report = {
        "type": "assistant",
        "timestamp": "2026-12-06T00:00:03Z",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": "mcp__plugin_agent-toolkit_agents_server__send_to_user",
                    "input": {"message": "**送った報告**"},
                }
            ]
        },
    }
    result = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "{}"}]}}
    other = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": "t9", "name": "mcp__agents_server__show", "input": {"message": "x"}}]
        },
    }
    after = {"type": "assistant", "message": {"content": [{"type": "text", "text": "報告の後"}]}}
    with latest.open("a", encoding="utf-8") as stream:
        stream.write("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in (report, result, other, after)))

    page = read_page(supervisor, before=None, limit=3, claude_home=tmp_path / "claude", codex_home=tmp_path / "codex")

    assert [(event["kind"], event["text"]) for event in page.events] == [
        ("assistant", "g3-応答5"),
        ("assistant", "**送った報告**"),
        ("assistant", "報告の後"),
    ]
    assert page.events[1]["timestamp"] == datetime.datetime.fromisoformat("2026-12-06T00:00:03Z").astimezone().isoformat()
    assert report["timestamp"] == "2026-12-06T00:00:03Z"
    texts, _ = _read_all(supervisor, tmp_path, 2)
    assert texts == [*_expected(), "**送った報告**", "報告の後"]


def test_generation_without_record_is_skipped(tmp_path: pathlib.Path) -> None:
    supervisor, _ = _setup(tmp_path)
    next(iter((tmp_path / "codex" / "sessions").rglob("*.jsonl"))).unlink()

    texts, _ = _read_all(supervisor, tmp_path, 5)

    assert texts == [text for text in _expected() if not text.startswith("g2-")]


@pytest.mark.asyncio
async def test_api_returns_pages_and_supervisor_state(tmp_path: pathlib.Path) -> None:
    supervisor, _ = _setup(tmp_path)
    app = quart.Quart(__name__)
    context = _context(tmp_path)
    shell_routes.register_error_handlers(app)
    process_loop_transcript.register(app, context, directory=lambda: supervisor)
    client = app.test_client()

    first = await (await client.get("/api/process-loop/transcript?limit=2")).get_json()
    second = await (await client.get(f"/api/process-loop/transcript?limit=2&before={first['before']}")).get_json()
    rejected = await client.get("/api/process-loop/transcript?before=9:0")

    assert [event["text"] for event in first["events"]] == ["g3-起こし5", "g3-応答5"]
    assert first["events"][1]["html"] == "<p>g3-応答5</p>\n"
    assert first["running"] is False and first["host"] is None
    assert [event["text"] for event in second["events"]] == ["g3-起こし4", "g3-応答4"]
    assert rejected.status_code == 400

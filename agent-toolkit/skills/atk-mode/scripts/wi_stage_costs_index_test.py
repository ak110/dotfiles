from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import shutil
import sqlite3
from typing import Any

import pytest
import wi_stage_costs_records as records
from agent_toolkit._common import usage_observation
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs import main

LANE = "10000000-0000-4000-8000-000000000001"
REVIEW = "10000000-0000-4000-8000-000000000002"
WRITER = "10000000-0000-4000-8000-000000000003"
ORCHESTRATOR = "10000000-0000-4000-8000-000000000004"
ADDED = "10000000-0000-4000-8000-000000000005"
SUPERVISOR = "20000000-0000-4000-8000-000000000001"
WI = "20261206-000000-001.md"


def _at(hour: float) -> str:
    return (datetime.datetime(2026, 12, 6, tzinfo=datetime.UTC) + datetime.timedelta(hours=hour)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _response(identity: str, hour: float | None, size: int, *, reads: str = "") -> list[dict[str, Any]]:
    content = [{"type": "tool_use", "id": f"call-{identity}", "name": "Read", "input": {"file_path": reads}}] if reads else []
    usage = {"input_tokens": size, "output_tokens": 1}
    message = {"id": identity, "model": "claude-sonnet-5", "usage": usage, "content": content}
    stamp = {} if hour is None else {"timestamp": _at(hour)}
    result = {"type": "tool_result", "tool_use_id": f"call-{identity}", "content": "本文" * 100}
    return [
        {"type": "assistant", **stamp, "message": message},
        *([{"type": "user", **stamp, "message": {"content": [result]}}] if reads else []),
    ]


class _Place:
    def __init__(self, root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
        self.state, self.claude, self.notes = root / "state", root / "claude", root / "notes"
        self._codex, self._capsys = root / "codex", capsys
        self.read: list[str] = []
        original = records._read_files  # noqa: SLF001

        def reading(files: records.RecordFiles, *options: Any) -> records._Usage:
            self.read.extend(path.stem for path in files[1])
            return original(files, *options)

        monkeypatch.setattr(records, "_read_files", reading)
        monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
        for session_id, role, launcher in (
            (LANE, "exec", SUPERVISOR),
            (REVIEW, "exec-review", LANE),
            (WRITER, "add-wi", ORCHESTRATOR),
            (ORCHESTRATOR, None, SUPERVISOR),
        ):
            self.register(session_id, role, launcher)
        path = self.state / "process-loop" / "supervisor" / "state.json"
        path.parent.mkdir(parents=True)
        generations = [{"generation": 1, "session_id": ORCHESTRATOR, "reason": "起動"}]
        path.write_text(json.dumps({"supervisor_id": SUPERVISOR, "orchestrators": generations}), encoding="utf-8")

    def register(self, session_id: str, role: str | None, launcher: str, *, hour: float = 0) -> None:
        path = self.state / "agents-server" / "sessions" / f"{session_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        info = {
            "session_id": session_id,
            "engine": "claude",
            "label": "",
            "launcher_session_id": launcher,
            "created_at": _at(hour),
            **({"task_role": f"{role}.subagent.md"} if role else {}),
        }
        path.write_text(json.dumps(info), encoding="utf-8")

    def record(self, session_id: str, *responses: list[dict[str, Any]], subagent: str = "", age: int = 60) -> pathlib.Path:
        path = self.claude / "projects" / "p" / f"{session_id}.jsonl"
        if subagent:
            path = path.with_suffix("") / "subagents" / f"agent-{subagent}.jsonl"
        write_jsonl(path, [row for response in responses for row in response])
        stamp = path.stat().st_mtime - age
        os.utime(path, (stamp, stamp))
        return path

    def wi(self, state: str) -> None:
        path = self.notes / "2026" / "12" / WI
        path.parent.mkdir(parents=True, exist_ok=True)
        text = f"---\ntarget_repo: r\nstate: {state}\n---\n\n## 処理結果\n\n- 処理日時: {_at(5)}\n"
        path.write_text(text, encoding="utf-8")

    def table(self, since: float, until: float, output: str = "--table", *extra: str) -> str:
        self.read.clear()
        places = {"state-dir": self.state, "claude-home": self.claude, "codex-home": self._codex, "wi-dir": self.notes}
        options = [text for name, value in places.items() for text in (f"--{name}", str(value))]
        assert (
            main(["period", *options, "--since", _at(since), "--until", _at(until), *([output] if output else []), *extra]) == 0
        )
        return self._capsys.readouterr().out

    def without_index(self, since: float, until: float, output: str = "--table", *extra: str) -> str:
        index = self.state / "session-review" / "wi-stage-costs"
        kept = index.with_name("kept")
        index.rename(kept)
        try:
            return self.table(since, until, output, *extra)
        finally:
            shutil.rmtree(index)
            kept.rename(index)


@pytest.fixture(name="place")
def _place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Place:
    place = _Place(tmp_path, monkeypatch, capsys)
    place.record(ORCHESTRATOR, _response("o1", 1, 10), _response("o2", 4, 20))
    place.record(
        LANE,
        _response("l1", 1, 30, reads="/p/skills/a/SKILL.md"),
        _response("l2", 2, 40),
        _response("l3", 5, 50, reads="/p/b.py"),
    )
    place.record(LANE, _response("n1", 1, 60, reads="/p/skills/a/SKILL.md"), _response("n2", 2, 70), subagent="a")
    place.record(REVIEW, _response("r1", 1, 80), _response("r2", 2, 90))
    place.record(WRITER, _response("w1", 1, 11), _response("w2", 2, 12))
    place.wi("processing")
    return place


@pytest.mark.parametrize("output", ["--table", "--summary", ""])
def test_moved_period_reads_only_new_records(place: _Place, output: str) -> None:
    place.table(0, 6, output)
    assert set(place.read) == {ORCHESTRATOR, LANE, REVIEW, WRITER}

    place.record(LANE, _response("l1", 1, 30), _response("l4", 6.5, 55), age=30)
    place.register(ADDED, "exec-review", LANE, hour=6)
    place.record(ADDED, _response("x1", 6.2, 13))
    place.wi("adopted")
    moved = place.table(3, 7, output)
    assert sorted(place.read) == [LANE, ADDED]
    assert moved == place.without_index(3, 7, output)

    assert place.table(4, 7, output) == place.without_index(4, 7, output)
    place.table(4, 7, output)
    assert not place.read
    # 終わりが過去の集計は、その後に始まった会話の値を消さない。 pyfltr: allow-comment(判断の理由)
    place.record(REVIEW, _response("r1", 1, 81), age=30)
    place.table(4, 6, output)
    assert place.read == [REVIEW]
    place.table(4, 7, output)
    assert not place.read


def test_earlier_period_includes_responses_omitted_from_the_saved_values(place: _Place) -> None:
    place.record(REVIEW, _response("r1", 1, 80), _response("r3", None, 5), _response("r2", 2, 90))
    for since, until in ((4.5, 6), (5, 6), (3, 6), (1.5, 6), (0, 6), (2, 2.5), (0, 3)):
        expected = place.without_index(since, until) if since != 4.5 else None
        actual = place.table(since, until)
        assert expected is None or actual == expected
        assert "欠測: 費用を読めない会話1件" in actual


def test_unreadable_record_is_read_again_next_time(place: _Place, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(records, "_load_records", lambda _path: None)
        patch.setattr(records, "historical_records", lambda *_args, **_options: None)
        broken = place.table(0, 6)
    actual = place.table(0, 6)
    assert actual != broken
    assert actual == place.without_index(0, 6)


def test_broken_index_is_rebuilt(place: _Place) -> None:
    expected = place.table(0, 6)
    for path in (place.state / "session-review" / "wi-stage-costs").glob("*.json"):
        saved = json.loads(path.read_bytes())
        for entry in saved["entries"].values():
            entry[-1] = "AAAA"
        path.write_text(json.dumps(saved), encoding="utf-8")
    assert place.table(0, 6) == expected
    assert set(place.read) == {ORCHESTRATOR, LANE, REVIEW, WRITER}


def test_missing_review_follows_the_summary(place: _Place) -> None:
    place.wi("adopted")
    place.record(LANE, _response("lane", 1, 1_000_000))
    intact = place.table(0, 6, "--summary", "--host", "peer")
    path = place.claude / "projects" / "p" / f"{REVIEW}.jsonl"
    moved = path.rename(place.state / "saved")
    api = json.loads(place.table(0, 6, ""))["api_cost"]
    assert api["missing_sessions"] == [REVIEW]
    assert api["methods"]["weekly_forecast_usd"] is None
    assert "合計と割合は既知分" in place.table(0, 6)
    partial = place.table(0, 6, "--summary", "--host", "peer")
    assert json.loads(partial)["missing_sessions"] == 1

    def combined(remote: str) -> str:
        return place.table(0, 6, "--table", "--host", "local", "--remote", remote)

    assert "localで費用を読めない会話1件" in combined(intact)
    moved.rename(path)
    assert "peerで費用を読めない会話1件" in combined(partial)
    assert "| 合計 |  | 4.00 | 不明 | 不明 | 不明 |" in combined(partial)
    assert "| 合計 |  | 4.00 | 不明 | 4.00 | 不明 |" in combined(intact)
    assert "欠測" not in combined(intact)
    assert json.loads(place.table(0, 6, ""))["api_cost"]["methods"]["weekly_forecast_usd"] is not None


@pytest.mark.parametrize("extra", [(), ("--self-reviews",)])
def test_detail_skips_old_bodies_but_keeps_undated_and_updated_records(
    place: _Place, monkeypatch: pytest.MonkeyPatch, extra: tuple[str, ...]
) -> None:
    place.register(ADDED, "add-wi", ORCHESTRATOR)
    place.record(ADDED, _response("old", 1, 10), _response("unknown", None, 15))
    loaded = []
    original = records._load_records

    def read(path: str) -> Any:
        loaded.append(pathlib.Path(path).stem)
        return original(path)

    monkeypatch.setattr(records, "_load_records", read)
    first = place.table(3, 7, "", *extra)
    assert ADDED in loaded
    assert REVIEW not in loaded and WRITER not in loaded
    assert ADDED in json.loads(first)["api_cost"]["missing_sessions"]
    place.record(WRITER, _response("w1", 1, 11), _response("w2", 5, 12), _response("w3", 9, 13))
    moved = place.table(4, 8, "", *extra)
    assert place.read == [WRITER]
    with monkeypatch.context() as patch:
        patch.setattr(records, "historical_records", lambda *_args, **_options: None)
        assert moved == place.without_index(4, 8, "", *extra)


def test_zero_usage_synthetic_only_session_is_not_missing(place: _Place) -> None:
    place.wi("adopted")
    place.record(LANE, _response("lane", 1, 1_000_000))
    place.register(ADDED, "exec", SUPERVISOR, hour=2)
    synthetic = {
        "type": "assistant",
        "timestamp": _at(2),
        "message": {
            "id": "syn",
            "model": "<synthetic>",
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    }
    place.record(ADDED, [synthetic])

    reset = datetime.datetime(2026, 12, 13, tzinfo=datetime.UTC).timestamp()
    identity = json.dumps(["claude", "acct", "weekly_all", "all"])
    with contextlib.closing(sqlite3.connect(place.state / "usage-observations.sqlite3")) as db, db:
        for command in usage_observation._SCHEMA.split(";"):  # noqa: SLF001
            if command.strip():
                db.execute(command)
        for seq, (hour, used) in enumerate(((0, 10.0), (5, 11.0)), 1):
            stamp = datetime.datetime(2026, 12, 6, hour, tzinfo=datetime.UTC).timestamp()
            window = {
                "engine": "claude",
                "account": "acct",
                "window_id": "weekly_all",
                "scope": "all",
                "contract": "pro",
                "duration_seconds": 604800.0,
                "resets_at": reset,
                "used_percent": used,
                "observed_at": stamp,
            }
            db.execute(
                "INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (seq, identity, "claude", stamp, 1, seq, None, json.dumps({"window": window})),
            )

    api = json.loads(place.table(0, 6, ""))["api_cost"]
    assert api["missing_sessions"] == []
    assert api["total_usd"] is not None
    assert "<synthetic>" not in api["by_model"]

    table = place.table(0, 6)
    assert table == place.without_index(0, 6)
    assert "欠測" not in table
    expected_usd = api["known_usd"]
    expected_limit = expected_usd / 1.0 * 100 / 900
    assert f"| 合計 |  | {expected_usd:.2f} | {expected_limit:.2f} | {expected_usd:.2f} | 9.0倍 |" in table

    lost = "40000000-0000-4000-8000-000000000001"
    empty = "40000000-0000-4000-8000-000000000002"
    no_usage = "40000000-0000-4000-8000-000000000003"
    for sid in (lost, empty, no_usage):
        place.register(sid, "exec", SUPERVISOR, hour=2)
    place.record(empty, [{"type": "user", "timestamp": _at(2), "message": {"content": "hello"}}])
    place.record(no_usage, [{"type": "assistant", "timestamp": _at(2), "message": {"id": "no-usage", "model": "<synthetic>"}}])

    with_missing = json.loads(place.table(0, 6, ""))["api_cost"]
    assert with_missing["missing_sessions"] == [lost, empty, no_usage]
    assert with_missing["total_usd"] is None
    missing_table = place.table(0, 6)
    assert "欠測: 費用を読めない会話3件" in missing_table
    assert f"| 合計 |  | {expected_usd:.2f} | 不明 | 不明 | 不明 |" in missing_table

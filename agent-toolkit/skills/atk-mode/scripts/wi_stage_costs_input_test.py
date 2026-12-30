from __future__ import annotations

import argparse
import datetime
import json
import pathlib

import pytest
import wi_stage_costs
import wi_stage_costs_records
from agent_toolkit._common import display_time, session_layout, session_record_paths
from wi_stage_costs import main
from wi_stage_costs_records import _RecordSources

_SINCE = "2026-12-19T03:00:00+09:00"
_UNTIL = "2026-12-19T04:00:00+09:00"
_V4_ID = "10000000-0000-4000-8000-000000000001"
_V7_ID = "01a24ad2-42bf-7d90-881b-55c4580673f5"


@pytest.mark.parametrize("flag", ["--since", "--until"])
@pytest.mark.parametrize("value", ["2026-12-19T03:00:00", "2026-12-19"])
def test_period_requires_offset_before_reading_records(
    capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, flag: str, value: str
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    valid = {"--since": _SINCE, "--until": _UNTIL}
    valid[flag] = value
    with pytest.raises(SystemExit, match="2"):
        main(["period", "--state-dir", str(state), "--since", valid["--since"], "--until", valid["--until"]])
    output = capsys.readouterr()
    assert not output.out
    assert f"{flag}:" in output.err and "+09:00" in output.err
    assert list(state.iterdir()) == []


@pytest.mark.parametrize(
    ("since", "options", "flag"),
    [
        (_UNTIL, [], "--since"),
        ("2026-12-19T00:00:00Z", [], "--since"),
        (_SINCE, ["--table", "--summary", "--remote", "invalid"], "--summary"),
    ],
)
def test_period_rejects_conflicting_inputs(tmp_path, capsys, since, options, flag):
    with pytest.raises(SystemExit, match="2"):
        main(["period", "--state-dir", str(tmp_path), "--since", since, "--until", _UNTIL, *options])
    result = capsys.readouterr()
    assert not result.out
    assert flag in result.err


def test_period_accepts_offset_and_utc_for_the_same_instant(capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path) -> None:
    inputs = [
        (_SINCE, _UNTIL),
        ("2026-12-18T18:00:00Z", "2026-12-18T19:00:00Z"),
    ]
    actual = []
    for since, until in inputs:
        assert (
            main(
                [
                    "period",
                    "--state-dir",
                    str(tmp_path / "state"),
                    "--claude-home",
                    str(tmp_path / "claude"),
                    "--codex-home",
                    str(tmp_path / "codex"),
                    "--since",
                    since,
                    "--until",
                    until,
                ]
            )
            == 0
        )
        actual.append(json.loads(capsys.readouterr().out))
    assert actual[0] == actual[1]
    assert datetime.datetime.fromisoformat(actual[0]["since"]) == datetime.datetime.fromisoformat(_SINCE)
    assert datetime.datetime.fromisoformat(actual[0]["until"]) == datetime.datetime.fromisoformat(_UNTIL)
    assert display_time.parse_or_utc("2026-12-18T18:00:00") == datetime.datetime.fromisoformat(_SINCE)


def _touch(path: pathlib.Path) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def test_period_record_index_preserves_legacy_codex_precedence_and_movement(tmp_path: pathlib.Path) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    legacy = _RecordSources(codex, claude, state, indexed=False)
    indexed = _RecordSources(codex, claude, state, indexed=True)
    name = f"rollout-2026-12-18T18-00-00-{_V4_ID}.jsonl"
    active = _touch(codex / "sessions" / "2026" / "12" / "18" / name)
    archived = codex / "archived_sessions" / name
    assert indexed.find(_V4_ID) == legacy.find(_V4_ID) == session_record_paths.SessionRecord("codex", (active,))
    archived.parent.mkdir()
    active.rename(archived)
    assert indexed.find(_V4_ID) == legacy.find(_V4_ID) == session_record_paths.SessionRecord("codex", (archived,))
    _touch(active)
    name_v7 = f"rollout-2026-12-06T10-07-03-{_V7_ID}.jsonl"
    _touch(codex / "sessions" / "2026" / "09" / "05" / name_v7)
    archived_v7 = _touch(codex / "archived_sessions" / name_v7)
    fresh = _RecordSources(codex, claude, state, indexed=True)
    assert fresh.find(_V4_ID) == legacy.find(_V4_ID) == session_record_paths.SessionRecord("codex", (archived,))
    assert fresh.find(_V7_ID) == legacy.find(_V7_ID) == session_record_paths.SessionRecord("codex", (archived_v7,))
    recent = _touch(codex / "sessions" / "2026" / "12" / "06" / name_v7)
    assert fresh.find(_V7_ID) == legacy.find(_V7_ID) == session_record_paths.SessionRecord("codex", (recent,))
    subagent = _touch(claude / "projects" / "fixture" / "parent" / "subagents" / "agent-a1.jsonl")
    assert fresh.find("agent-a1") == legacy.find("agent-a1") == session_record_paths.SessionRecord("claude", (subagent,))
    assert fresh.find("missing-01") is None


def test_period_record_index_preserves_codex_filename_requirement(tmp_path: pathlib.Path) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    _touch(codex / "archived_sessions" / f"rollout-{_V4_ID}.jsonl")
    legacy = _RecordSources(codex, claude, state, indexed=False)
    indexed = _RecordSources(codex, claude, state, indexed=True)
    assert legacy.find(_V4_ID) is None
    assert indexed.find(_V4_ID) is None


@pytest.mark.parametrize("engine", ["agy", "opencode"])
def test_period_record_index_preserves_codex_priority_before_compatible_logs(tmp_path: pathlib.Path, engine: str) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    lower = _touch(session_layout.session_log_path("fixture-root", _V7_ID, state, engine=engine))
    older = _touch(codex / "sessions" / "2026" / "09" / "05" / f"rollout-2026-12-06T10-07-03-{_V7_ID}.jsonl")
    legacy = _RecordSources(codex, claude, state, indexed=False)
    indexed = _RecordSources(codex, claude, state, indexed=True)
    assert indexed.find(_V7_ID) == legacy.find(_V7_ID) == session_record_paths.SessionRecord("codex", (older,))
    older.unlink()
    assert indexed.find(_V7_ID) == legacy.find(_V7_ID) == session_record_paths.SessionRecord(engine, (lower,))


def test_period_rebuilds_index_when_a_preferred_record_arrives(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    _touch(session_layout.session_log_path("fixture-root", _V7_ID, state))
    arrivals = []
    older = codex / "sessions" / "2026" / "09" / "05" / f"rollout-2026-12-06T10-07-03-{_V7_ID}.jsonl"

    def summarize(_args: argparse.Namespace, sources: _RecordSources) -> dict[str, str]:
        found = sources.find(_V7_ID)
        assert found is not None
        arrivals.append((found.engine, sources._index is not None))
        if len(arrivals) == 1:
            _touch(older)
        return {"engine": found.engine}

    monkeypatch.setattr(wi_stage_costs, "_period_costs", summarize)
    args = argparse.Namespace(codex_home=codex, claude_home=claude, state_dir=state, self_reviews=False)
    assert wi_stage_costs.period_costs(args) == {"engine": "codex"}
    assert arrivals == [("agy", True), ("codex", True)]


def test_period_record_layout_keeps_appends_and_detects_replaced_files(tmp_path: pathlib.Path) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    path = _touch(claude / "projects" / "fixture" / f"{_V4_ID}.jsonl")
    sources = _RecordSources(codex, claude, state, indexed=True)
    layout = sources.record_layout()
    assert layout is not None
    with path.open("a", encoding="utf-8") as record:
        record.write("{}\n")
    assert sources.record_layout() == layout
    replacement = _touch(path.with_suffix(".tmp"))
    replacement.replace(path)
    assert sources.record_layout() != layout


def test_period_uses_original_search_when_layout_is_uncertain(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    _touch(claude / "projects" / "fixture" / f"{_V4_ID}.jsonl")
    observed: list[_RecordSources] = []

    def denied(*_args: object) -> None:
        raise PermissionError("synthetic unreadable directory")

    def summarize(_args: argparse.Namespace, sources: _RecordSources) -> dict[str, str]:
        observed.append(sources)
        return {"engine": "test"}

    monkeypatch.setattr(wi_stage_costs_records, "_record_tree", denied)
    monkeypatch.setattr(wi_stage_costs, "_period_costs", summarize)
    args = argparse.Namespace(codex_home=codex, claude_home=claude, state_dir=state, self_reviews=False)
    assert wi_stage_costs.period_costs(args) == {"engine": "test"}
    assert len(observed) == 1 and observed[0]._index is None


@pytest.mark.parametrize(("requested", "attempts"), [(True, [True, True, False]), (False, [True])])
def test_period_repeats_only_when_requested_records_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, requested: bool, attempts: list[bool]
) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    _touch(claude / "projects" / "fixture" / f"{_V4_ID}.jsonl")
    indexed = []

    def summarize(_args: argparse.Namespace, sources: _RecordSources) -> dict[str, int]:
        indexed.append(sources._index is not None)
        if len(indexed) <= 2:
            arrival = f"arrival-{len(indexed)}"
            if requested:
                assert sources.find(arrival) is None
            _touch(claude / "projects" / "fixture" / f"{arrival}.jsonl")
        return {"attempt": len(indexed)}

    monkeypatch.setattr(wi_stage_costs, "_period_costs", summarize)
    args = argparse.Namespace(codex_home=codex, claude_home=claude, state_dir=state, self_reviews=False)
    assert wi_stage_costs.period_costs(args) == {"attempt": len(attempts)}
    assert indexed == attempts


def test_table_layout_ignores_only_unrelated_arrivals(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex, claude, state = (tmp_path / part for part in ("codex", "claude", "state"))
    active = _touch(codex / "sessions/2026/12/06" / f"rollout-start-{_V7_ID}.jsonl")
    sources = _RecordSources(codex, claude, state, indexed=True)
    before = sources.record_layout()
    assert before is not None

    def unexpected(*_args: object) -> None:
        pytest.fail("UUIDv7の保存先を識別子ごとに列挙した")

    monkeypatch.setattr(session_record_paths, "codex_thread_directories", unexpected)
    assert sources.find(_V7_ID) == session_record_paths.SessionRecord("codex", (active,))
    _touch(claude / "projects/p" / f"{_V4_ID}.jsonl")
    other = sources.record_layout()
    assert other and sources.same_records(before, other)
    _touch(claude / "projects/p" / f"{_V7_ID}.jsonl")
    preferred = sources.record_layout()
    assert preferred and not sources.same_records(before, preferred)


@pytest.mark.parametrize("runtime", ["codex", "claude", "agy"])
def test_period_preserves_old_samples_and_checks_late_and_untimed_responses(tmp_path: pathlib.Path, runtime: str) -> None:
    from wi_stage_costs_history import historical_records

    path = tmp_path / "record.jsonl"
    since = datetime.datetime.fromisoformat(_SINCE)
    usage = {"input_tokens": 100, "output_tokens": 1}
    row = {
        "codex": {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": usage}}},
        "claude": {"type": "assistant", "message": {"usage": usage}},
        "agy": {"type": "agent_response", "usage": usage},
    }[runtime]
    old = json.dumps(dict(row, timestamp="2026-12-18T17:59:59Z")) + "\n"
    path.write_text(old, encoding="utf-8")
    assert historical_records(path, runtime, since, lane=False)
    for stamp in ("2026-12-18T18:00:00Z", None):
        path.write_text(old + json.dumps(dict(row, timestamp=stamp)) + "\n" + old, encoding="utf-8")
        assert historical_records(path, runtime, since, lane=False) is None


@pytest.mark.parametrize("options", [["--remote", "costs.json"], ["--exclude", "host", "停止中"]])
def test_period_places_require_the_table_as_the_help_says(tmp_path, capsys, options):
    assert main(["period", "--state-dir", str(tmp_path), "--since", _SINCE, "--until", _UNTIL, *options]) == 2
    assert "--table" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="0"):
        main(["period", "--help"])
    described = capsys.readouterr().out.rpartition(f"  {options[0]} ")[2].partition("\n  --")[0]
    assert "table" in described and "必須" in described

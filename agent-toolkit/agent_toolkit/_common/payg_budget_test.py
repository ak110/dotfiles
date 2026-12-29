from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import time
import types
import typing

import pytest

from agent_toolkit._common import (
    agy_usage_models,
    payg_budget,
    payg_ledgers,
    payg_spending,
)


def test_parse_and_normalize_budget() -> None:
    assert payg_budget.parse_budget("0") == 0.0
    assert payg_budget.parse_budget("30") == 30.0
    assert payg_budget.parse_budget("12.5") == 12.5
    assert payg_budget.parse_budget("unlimited") is None
    assert payg_budget.normalize_budget("0.0") == "0"
    assert payg_budget.normalize_budget("30.0") == "30"
    assert payg_budget.normalize_budget("12.50") == "12.5"
    assert payg_budget.normalize_budget(" unlimited ") == "unlimited"

    for invalid in ("-1", "nan", "inf", "abc", ""):
        with pytest.raises(ValueError):
            payg_budget.parse_budget(invalid)


def test_week_start_jst_is_sunday_midnight() -> None:
    sunday = datetime.datetime(2026, 12, 6, 23, 30, tzinfo=payg_budget.JST)
    start = payg_budget.week_start_jst(sunday)
    assert start == datetime.datetime(2026, 12, 6, 0, 0, tzinfo=payg_budget.JST)
    assert payg_budget.week_start_jst(start - datetime.timedelta(microseconds=1)) == start - datetime.timedelta(days=7)
    assert payg_budget.week_start_jst(start.astimezone(datetime.UTC)) == start
    assert payg_budget.week_start_jst(start + datetime.timedelta(days=1)) == start


def test_spend_sample_uses_only_observed_values() -> None:
    first = payg_budget._spend_sample(10, 100, 0, None)
    assert first.estimate(102) == (10, 20)
    assert first.estimate(99) == (10, 0)
    simultaneous = payg_budget._spend_sample(20, 100, 10, first)
    assert simultaneous.estimate(103) == (20, 6)
    later = payg_budget._spend_sample(40, 160, 1000, first)
    assert later.estimate(163) == (40, 1.5)
    assert first.estimate(102) == (10, 20)


def test_weekly_spend_cache_refreshes_at_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    readings = iter([100.0, 102.0, 159.0, 160.0, 163.0, 220.0, 221.0])
    amounts = iter([10.0, 40.0, 20.0])
    monkeypatch.setattr(payg_budget, "monotonic", lambda: next(readings))
    monkeypatch.setattr(payg_budget, "time", types.SimpleNamespace(time=lambda: start.timestamp() + 100))
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *args, **kwargs: next(amounts))
    monkeypatch.setattr(payg_budget, "_spend_cache", {})

    assert payg_budget._cached_weekly_spend("claude", start) == pytest.approx((10.0, 0.2))
    assert payg_budget._cached_weekly_spend("claude", start) == pytest.approx((10.0, 5.9))
    assert payg_budget._cached_weekly_spend("claude", start) == (40.0, 1.5)
    assert payg_budget._cached_weekly_spend("claude", start) == (20.0, 0.0)


def test_check_payg_budget_enforces_limit_unlimited_and_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 25.0)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    within = payg_budget.check_payg_budget("codex", "30")
    assert within.allowed
    assert within.remaining_usd == 5.0

    exceeded = payg_budget.check_payg_budget("codex", "25")
    assert not exceeded.allowed
    assert exceeded.remaining_usd == 0.0

    unlimited = payg_budget.check_payg_budget("codex", "unlimited")
    assert unlimited.allowed
    assert unlimited.unlimited
    assert unlimited.remaining_usd is None

    zero = payg_budget.check_payg_budget("claude", "0")
    assert not zero.allowed
    assert zero.budget_usd == 0.0
    assert zero.used_usd == 0.0


@pytest.mark.parametrize("swap_locations", [False, True])
@pytest.mark.parametrize(
    ("copies", "expected"),
    [("prefix", 1.5), ("distinct_tails", 1.5), ("distinct_charges", 3), ("same_stamp", 3), ("priority", 3)],
)
def test_codex_weekly_charges_do_not_depend_on_how_rollouts_are_copied(
    tmp_path: pathlib.Path, swap_locations: bool, copies: str, expected: float
) -> None:
    codex = tmp_path / "codex"
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    before, now = (start + datetime.timedelta(seconds=offset) for offset in (-1, 1))
    session_id = "01a227d1-ed98-7000-8000-000000000000"
    logfile = f"rollout-2026-11-28T23-59-59-{session_id}.jsonl"

    def sample(moment: datetime.datetime, output: int) -> dict:
        return {
            "type": "event_msg",
            "timestamp": moment.isoformat(),
            "payload": {"type": "token_count", "info": {"last_token_usage": {"output_tokens": output}}},
        }

    prefix = [{"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}, sample(before, 150_000)]
    if copies == "priority":
        prefix[0]["payload"]["serviceTier"] = "priority"
    entries = [*prefix, sample(now, 50_000)]
    active = codex / "sessions" / "2026" / "11" / "28" / logfile
    archived = codex / "archived_sessions" / logfile
    if copies == "prefix":
        left, right = prefix, entries
    elif copies == "same_stamp":
        repeated = [*entries, sample(now, 50_000)]
        left, right = [*repeated, {"type": "response_item"}], [*repeated, {"type": "session_meta"}]
    elif copies == "distinct_charges":
        left, right = [*entries, {"type": "response_item"}], [*entries, sample(now + datetime.timedelta(seconds=1), 50_000)]
    else:
        left, right = [*entries, {"type": "response_item"}], [*entries, {"type": "session_meta"}]
    combinations = ((active, right), (archived, left)) if swap_locations else ((active, left), (archived, right))
    for path, content in combinations:
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(map(json.dumps, content)), encoding="utf-8")
        os.utime(path, (before.timestamp(), before.timestamp()))
    found = payg_ledgers.session_charges(
        "codex", {session_id}, start, start + datetime.timedelta(days=7), codex_home=codex, state_root=tmp_path / "state"
    )[session_id]
    assert found.complete and sum(usd for _, usd in found.amounts.values()) == expected


def test_unchanged_records_are_not_parsed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime(2026, 11, 29, 0, 0, 1, tzinfo=payg_budget.JST)
    stamp = (now + datetime.timedelta(seconds=1)).timestamp()
    paths = {number: tmp_path / "claude" / "projects" / "work" / f"cached-session-{number}.jsonl" for number in range(2)}

    def response(identity: str) -> str:
        message = {"id": identity, "model": "claude-opus-5-5", "usage": {"output_tokens": 50_000}}
        return json.dumps({"type": "assistant", "timestamp": now.isoformat(), "message": message}) + "\n"

    def write(path: pathlib.Path, text: str, moment: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)
        os.utime(path, (moment, moment))

    for number, path in paths.items():
        write(path, response(f"first-{number}"), stamp)
    read: list[pathlib.Path] = []
    original = payg_ledgers.read_record

    def counting(path: pathlib.Path) -> tuple[list[dict], bool]:
        read.append(path)
        return original(path)

    monkeypatch.setattr(payg_ledgers, "read_record", counting)

    def total() -> float:
        start = payg_budget.week_start_jst(now)
        found = payg_ledgers.session_charges(
            "claude",
            {path.stem for path in paths.values()},
            start,
            start + datetime.timedelta(days=7),
            claude_home=tmp_path / "claude",
            state_root=tmp_path / "state",
        )
        return sum(usd for charges in found.values() for _, usd in charges.amounts.values())

    first = total()
    assert first > 0 and len(read) == 2
    read.clear()
    assert total() == first
    assert read == []
    write(paths[0], response("second-0"), stamp + 1)
    assert total() == pytest.approx(first * 3 / 2)
    assert read == [paths[0]]


def test_two_code_versions_do_not_discard_each_others_index(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    record = tmp_path / "record.jsonl"
    moment = start.timestamp() + 1

    def write(count: int) -> None:
        rows = [
            {
                "type": "assistant",
                "timestamp": (start + datetime.timedelta(minutes=number)).isoformat(),
                "message": {"id": f"r{number}", "model": "claude-opus-5-5", "usage": {"output_tokens": 50_000}},
            }
            for number in range(count)
        ]
        record.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        os.utime(record, (moment + count, moment + count))

    read: list[pathlib.Path] = []
    original = payg_ledgers.read_record
    monkeypatch.setattr(payg_ledgers, "read_record", lambda path: read.append(path) or original(path))

    def collect(version: str) -> object:
        monkeypatch.setattr(payg_ledgers.derived_index, "code_version", lambda _: version * 64)
        return payg_ledgers._record_charges("claude", [record], start, start + datetime.timedelta(days=7), tmp_path)

    write(1)
    alone = collect("a")
    assert collect("b") == alone and len(read) == 2
    read.clear()
    assert [collect(version) for version in "abab"] == [alone] * 4 and read == []
    write(2)
    appended = collect("a")
    assert appended != alone and collect("b") == appended and len(read) == 2

    indexes = {path.name.rsplit("-", 1)[1][0]: path for path in (tmp_path / "payg-budget").glob("claude-*.json")}
    assert indexes.keys() == {"a", "b"}
    unused = indexes["a"].stat().st_mtime - 25 * 3600
    os.utime(indexes["a"], (unused, unused))
    collect("b")
    assert not indexes["a"].exists() and indexes["b"].exists(), "使われなくなったバージョンの索引が残った"


def _gemini_records(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, records: dict[str, list[dict]]) -> None:
    monkeypatch.setattr(
        payg_budget.session_record_paths,
        "payg_record_paths",
        lambda _engine: [(name, tmp_path / f"{name}.jsonl") for name in records],
    )
    monkeypatch.setattr(payg_ledgers.state_paths, "state_dir", lambda: tmp_path / "state")
    for name, entries in records.items():
        (tmp_path / f"{name}.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")


_RESPONSE = {
    "type": "agent_response",
    "model": "gemini-4-neon",
    "usage": {"input_tokens": 10, "output_tokens": 5},
    "timestamp": "2026-12-14T01:00:00+00:00",
}


@pytest.mark.parametrize(
    ("records", "reason"),
    [
        ({}, payg_budget.NO_GEMINI_RECORD),
        ({"empty": [{"type": "user_input", "timestamp": "2026-12-14T01:00:00+00:00"}]}, payg_budget.NO_GEMINI_RECORD),
        ({"broken": [{**_RESPONSE, "usage": {"input_tokens": "10"}}]}, "agyの記録に、使用量か単価を読めない応答があります。"),
        ({"priced": [_RESPONSE]}, ""),
    ],
)
def test_gemini_models_tells_no_record_from_unreadable_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, records: dict[str, list[dict]], reason: str
) -> None:
    _gemini_records(monkeypatch, tmp_path, records)
    assert payg_budget.gemini_models()[1] == reason


def test_gemini_models_returns_the_candidate_name_for_a_record_with_effort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    entries = [{**_RESPONSE, "model": name} for name in ("gemini-helium-medium", "gemini-4-neon-high")]
    _gemini_records(monkeypatch, tmp_path, {"priced": entries})
    assert payg_budget.gemini_models() == (frozenset({"gemini-helium", "gemini-4-neon"}), "")
    _gemini_records(monkeypatch, tmp_path, {"unpriced": [{**_RESPONSE, "model": "gemini-9-neon-medium"}]})
    assert payg_budget.gemini_models() == (frozenset(), "agyの記録に、使用量か単価を読めない応答があります。")


def _settle(record: pathlib.Path, seconds_ago: float) -> None:
    moment = time.time() - seconds_ago
    os.utime(record, (moment, moment))


def test_gemini_models_rereads_only_changed_files_even_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _gemini_records(monkeypatch, tmp_path, {"priced": [_RESPONSE], "broken": [{**_RESPONSE, "usage": {}}]})
    for name in ("priced", "broken"):
        _settle(tmp_path / f"{name}.jsonl", 60)
    expected = (frozenset({"gemini-4-neon"}), "")
    assert payg_budget.gemini_models() == expected

    read: list[str] = []
    read_record = agy_usage_models.read_record
    monkeypatch.setattr(agy_usage_models, "read_record", lambda path: read.append(path.stem) or read_record(path))
    assert payg_budget.gemini_models() == expected
    assert read == [], "残した結果を使わず、変わらない記録を読み直した"

    with monkeypatch.context() as unpriced:
        unpriced.setattr(payg_ledgers.model_pricing, "MODEL_PRICES", {"gemini-helium": {}})
        assert payg_budget.gemini_models()[0] == frozenset(), "残した結果にも、今の単価の表を当てる"
    assert read == []

    with (tmp_path / "priced.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**_RESPONSE, "usage": {}}) + "\n")
    assert payg_budget.gemini_models()[1] == "agyの記録に、使用量か単価を読めない応答があります。"
    assert read == ["priced"]


def test_only_the_parsing_modules_decide_whether_the_kept_result_is_used() -> None:
    source = pathlib.Path(agy_usage_models.__file__).read_text(encoding="utf-8")
    assert [line for line in source.splitlines() if "agent_toolkit" in line] == [
        "from agent_toolkit._common import agy_records, record_rows"
    ]


def test_a_record_that_failed_to_open_once_is_read_again(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _gemini_records(monkeypatch, tmp_path, {"ended": [_RESPONSE]})
    path = tmp_path / "ended.jsonl"
    _settle(path, 60)
    opened: list[pathlib.Path] = []
    real_open = pathlib.Path.open

    def failing_once(self: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        if self == path:
            opened.append(self)
            if len(opened) == 1:
                raise OSError(24, "Too many open files")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", failing_once)
    models = [payg_budget.gemini_models()[0] for _ in range(3)]
    assert models == [frozenset(), {"gemini-4-neon"}, {"gemini-4-neon"}]
    assert len(opened) == 2


def test_a_payg_session_that_ended_without_usage_is_noticed(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    record = tmp_path / "priced.jsonl"
    record.write_text(json.dumps(_RESPONSE) + "\n", encoding="utf-8")
    monkeypatch.setattr(payg_budget.session_record_paths, "payg_record_paths", lambda _engine: [("priced", record)])
    monkeypatch.setattr(payg_ledgers.state_paths, "state_dir", lambda: tmp_path / "state")
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a")
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setattr(spending, "estimate_usd", lambda *_: 1.0)
    status = _gemini_status(budget_usd=20.0, allowed=True, reason="")
    turn = spending.open(status, launch="s", turn="1", model="m", role="delegate", session_id="running")
    assert payg_budget.gemini_models() == (frozenset({"gemini-4-neon"}), "")
    spending.end(turn, "finished")
    assert payg_budget.gemini_models() == (frozenset(), "agyの従量課金の使用量またはモデル単価を確認できません。")


def _gemini_status(**changes: object) -> payg_budget.PaygBudgetStatus:
    base = payg_budget.PaygBudgetStatus(
        engine="gemini",
        raw="0",
        budget_usd=0.0,
        unlimited=False,
        used_usd=0.0,
        week_start=datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC),
        allowed=False,
        reason=payg_budget.NO_GEMINI_RECORD,
    )
    return dataclasses.replace(base, **changes)


@pytest.mark.parametrize(
    ("changes", "key_configured", "expected"),
    [
        ({}, True, {"usage_state": "unknown"}),
        ({"reason": ""}, True, {"usage_state": "unknown"}),
        ({"usage_measured": True, "reason": ""}, True, {"usage_state": "zero"}),
        ({"usage_measured": True, "reason": ""}, False, {"usage_state": "unknown"}),
        ({"reason": payg_budget.UNREADABLE_GEMINI_RESPONSE}, True, {"usage_state": "unknown"}),
        ({"used_usd": 0.00001}, False, {"usage_state": "unknown"}),
        ({"used_usd": 0.00001, "usage_measured": True, "reason": ""}, True, {"usage_state": "positive"}),
        (
            {"reason": "agyの使用量を取得できません。"},
            False,
            {"reason": "agyの使用量を取得できません。", "usage_state": "unknown"},
        ),
        (
            {"reason": "agyの従量課金の使用量またはモデル単価を確認できません。"},
            True,
            {"reason": "agyの従量課金の使用量またはモデル単価を確認できません。", "usage_state": "unknown"},
        ),
    ],
)
def test_gemini_display_fields(changes: dict, key_configured: bool, expected: dict) -> None:
    if not key_configured:
        expected = {**expected, "key_configured": False}
    status = _gemini_status(**changes)
    original = status.to_json()
    assert payg_budget.display_fields(status, key_configured=key_configured) == expected
    assert status.to_json() == original


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_omission_needs_measurement(engine: str) -> None:
    skipped = payg_budget.check_payg_budget(engine, "0")
    assert payg_budget.display_fields(skipped, key_configured=False) == {"usage_state": "unknown"}
    measured = dataclasses.replace(skipped, usage_measured=True)
    assert payg_budget.display_fields(measured, key_configured=False) == {"usage_state": "zero"}
    assert payg_budget.display_fields(dataclasses.replace(measured, reason="失敗"), key_configured=False) == {
        "reason": "失敗",
        "usage_state": "unknown",
    }


@pytest.mark.parametrize("case", ["zero", "past", "unknown", "empty", "broken", "invalid", "missing", "absent", "no_turn"])
def test_weekly_zero_needs_priced_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    now = datetime.datetime(2026, 12, 9, 12, tzinfo=datetime.UTC)
    week_start = payg_budget.week_start_jst
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda moment=None: week_start(moment or now))
    monkeypatch.setattr(payg_budget, "time", types.SimpleNamespace(time=now.timestamp))
    spending = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=lambda: now)
    monkeypatch.setattr(payg_spending, "_default", spending)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    if case != "no_turn":
        status = dataclasses.replace(_gemini_status(reason=""), engine="claude", budget_usd=1000.0, allowed=True)
        spending.open(status, launch="s", turn="1", model="opus", role="delegate", session_id="measured")
    message = {"model": "unknown" if case == "unknown" else "claude-opus-5-5", "usage": {"output_tokens": 0}}
    if case in ("invalid", "missing"):
        message["usage"] = {"output_tokens": "invalid"} if case == "invalid" else {}
    moment = now - datetime.timedelta(days=10) if case == "past" else now
    entry = {"type": "assistant", "timestamp": moment.isoformat(), "message": message}
    path = tmp_path / "claude" / "projects" / "work" / "measured.jsonl"
    path.parent.mkdir(parents=True)
    if case != "absent":
        text = "" if case == "empty" else json.dumps(entry) + "\n"
        path.write_text(text + ("{bad}\n" if case == "broken" else ""), encoding="utf-8")
    for _ in range(2):
        shown = payg_budget.check_payg_budget("claude", "0", include_usage_when_disabled=True)
        assert shown.used_usd == 0 and not shown.allowed
        assert shown.usage_measured == (case in ("zero", "past", "no_turn"))

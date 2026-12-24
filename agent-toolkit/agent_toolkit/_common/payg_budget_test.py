from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import types
import typing

import pytest

from agent_toolkit._common import (
    payg_budget,
    payg_ledgers,
    session_cost_records,
    session_registry,
    session_registry_records,
    state_paths,
)
from agent_toolkit._testing import legacy_registry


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

    assert payg_budget._cached_weekly_spend("claude", "", start) == pytest.approx((10.0, 0.2))
    assert payg_budget._cached_weekly_spend("claude", "", start) == pytest.approx((10.0, 5.9))
    assert payg_budget._cached_weekly_spend("claude", "", start) == (40.0, 1.5)
    assert payg_budget._cached_weekly_spend("claude", "", start) == (20.0, 0.0)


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


@pytest.mark.parametrize(
    ("old_registry", "include_separable", "expected"), [(False, False, 6), (False, True, 7), (True, True, 1)]
)
def test_unseparated_claude_keeps_only_its_former_contribution(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    old_registry: bool,
    include_separable: bool,
    expected: float,
) -> None:
    start = datetime.datetime(2026, 11, 28, 15, tzinfo=datetime.UTC)
    previous = start - datetime.timedelta(seconds=1)
    current = start + datetime.timedelta(seconds=1)
    state = tmp_path / "state"
    project = tmp_path / "claude" / "projects" / "work"
    project.mkdir(parents=True)
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    def response(moment: datetime.datetime, tokens: int) -> dict:
        return {
            "type": "assistant",
            "timestamp": moment.isoformat(),
            "message": {"id": moment.isoformat(), "model": "claude-opus-5-5", "usage": {"input_tokens": tokens}},
        }

    def add(name, subscription, registered, entries):
        path = project / f"{name}.jsonl"
        path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
        updated = current.timestamp()
        os.utime(path, (updated, updated))
        legacy_registry.publish(
            name,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd=str(tmp_path),
            state_root=state,
            claude_connection="subscription" if subscription else "payg",
        )
        registry_path = session_registry.registry_directory(state) / f"{name}.json"
        os.utime(registry_path, (registered.timestamp(), registered.timestamp()))

    add(
        "ambiguous",
        False,
        previous if old_registry else current,
        [
            response(previous, 750_000),
            response(current, 2_000_000),
            {"type": "cost-state", "timestamp": current.isoformat(), "totalCostUSD": 6},
        ],
    )
    if include_separable:
        add("separable", False, current, [response(previous, 750_000), response(current, 250_000)])
    add("subscription", True, current, [response(current, 1_000_000)])

    assert payg_budget.weekly_payg_spend_usd("claude", now=current, state_root=state) == expected
    assert payg_budget.weekly_payg_spend_usd("codex", now=current, state_root=state, codex_payg_provider="test") == 0
    for cap in ("0", "1.50", "7", "unlimited"):
        status = payg_budget.check_payg_budget("claude", cap, now=current)
        assert status.allowed == (cap == "unlimited" or (cap != "0" and expected < float(cap)))
        assert status.used_usd == (0 if cap == "0" else expected)


@pytest.mark.parametrize("swap_locations", [False, True])
@pytest.mark.parametrize(
    ("copies", "expected"), [("prefix", 1.5), ("distinct_tails", 1.5), ("distinct_charges", 3), ("same_stamp", 3)]
)
def test_codex_weekly_charges_do_not_depend_on_how_rollouts_are_copied(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, swap_locations: bool, copies: str, expected: float
) -> None:
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    before, now = (start + datetime.timedelta(seconds=offset) for offset in (-1, 1))
    session_id = "01a227d1-ed98-7000-8000-000000000000"
    logfile = f"rollout-2026-11-28T23-59-59-{session_id}.jsonl"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="codex",
        cwd=str(tmp_path),
        state_root=state,
        codex_model_provider="test",
    )
    registry_path = session_registry.registry_directory(state) / f"{session_id}.json"
    os.utime(registry_path, (before.timestamp(), before.timestamp()))

    def sample(moment: datetime.datetime, output: int) -> dict:
        return {
            "type": "event_msg",
            "timestamp": moment.isoformat(),
            "payload": {"type": "token_count", "info": {"last_token_usage": {"output_tokens": output}}},
        }

    prefix = [{"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}, sample(before, 150_000)]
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
    status = payg_budget.check_payg_budget("codex", "2.25", now=now, codex_payg_provider="test")
    assert status.used_usd == expected
    assert status.allowed is (expected < 2.25)


@pytest.mark.parametrize("reverse_registry", [False, True])
def test_claude_legacy_eligibility_unions_aliases_before_charging(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reverse_registry: bool
) -> None:
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    before, now = (start + datetime.timedelta(seconds=offset) for offset in (-1, 1))
    state = tmp_path / "state"
    project = tmp_path / "claude" / "projects" / "work"
    project.mkdir(parents=True)
    registry = session_registry.registry_directory(state)
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    record = project / "eligible.jsonl"
    record.write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    {"type": "user", "timestamp": before.isoformat()},
                    {"type": "cost-state", "timestamp": now.isoformat(), "totalCostUSD": 6},
                ],
            )
        ),
        encoding="utf-8",
    )
    (project / "ineligible.jsonl").hardlink_to(record)
    os.utime(record, (now.timestamp(), now.timestamp()))
    for session_id, moment in (("eligible", now), ("ineligible", before)):
        legacy_registry.publish(
            session_id,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd=str(tmp_path),
            state_root=state,
            claude_connection="payg",
        )
        os.utime(registry / f"{session_id}.json", (moment.timestamp(), moment.timestamp()))
    glob = pathlib.Path.glob

    def ordered_glob(path, pattern, **kwargs):
        matched = glob(path, pattern, **kwargs)
        return iter(sorted(matched, reverse=reverse_registry)) if path == registry and pattern == "*.json" else matched

    monkeypatch.setattr(pathlib.Path, "glob", ordered_glob)
    status = payg_budget.check_payg_budget("claude", "1.5", now=now)
    assert status.used_usd == 6.0
    assert not status.allowed


@pytest.mark.parametrize("already_charged", [False, True])
def test_codex_legacy_and_weekly_union_counts_only_recorded_charges(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, already_charged: bool
) -> None:
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    start = datetime.datetime(2026, 11, 29, tzinfo=payg_budget.JST)
    before = start - datetime.timedelta(seconds=1)
    now = start + datetime.timedelta(seconds=1)
    session_id = "01a227d1-ed98-7000-8000-000000000000"
    filename = f"rollout-2026-11-28T23-59-59-{session_id}.jsonl"
    active = codex / "sessions" / "2026" / "11" / "28" / filename
    archive = codex / "archived_sessions" / filename
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="codex",
        cwd=str(tmp_path),
        state_root=state,
        codex_model_provider="test",
    )
    timestamp = now.timestamp()
    os.utime(session_registry.registry_directory(state) / f"{session_id}.json", (timestamp, timestamp))

    def tokens(moment: datetime.datetime, last: int | None, total: int) -> dict:
        info = {"total_token_usage": {"input_tokens": 0, "output_tokens": total, "total_tokens": total}}
        if last is not None:
            info["last_token_usage"] = {"input_tokens": 0, "output_tokens": last}
        return {
            "type": "event_msg",
            "timestamp": moment.isoformat(),
            "payload": {"type": "token_count", "info": info},
        }

    prefix = [{"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}}, tokens(before, 150_000, 150_000)]
    legacy_rows = [
        *prefix,
        tokens(now, 50_000 if already_charged else None, 200_000),
        {"type": "turn_context", "payload": {"model": "fixture-unknown-model"}},
        tokens(now + datetime.timedelta(seconds=1), 1_000, 201_000),
    ]
    weekly_rows = [*prefix, tokens(now, 50_000, 200_000), {"type": "session_meta"}]
    for path, rows in ((active, legacy_rows), (archive, weekly_rows)):
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        os.utime(path, (timestamp, timestamp))

    def total() -> float:
        return payg_budget.weekly_payg_spend_usd("codex", now=now, state_root=state, codex_payg_provider="test")

    old = session_cost_records.estimate_detail_cost("codex", active, legacy_rows, include_descendants=False)
    assert old["known_usd"] == (6 if already_charged else 4.5)
    path_source = payg_budget.session_record_paths.payg_record_paths
    paths = sorted(path_source("codex", codex_home=codex))
    for direction in (paths, paths[::-1]):
        monkeypatch.setattr(
            payg_budget.session_record_paths,
            "payg_record_paths",
            lambda *args, direction=direction, **kwargs: direction,
        )
        assert total() == 6
    assert not payg_budget.check_payg_budget("codex", "6", now=now, codex_payg_provider="test").allowed


@pytest.mark.parametrize("same_response", [False, True])
def test_claude_weekly_snapshot_and_legacy_estimate_count_an_overlap_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, same_response: bool
) -> None:
    state = tmp_path / "state"
    home = tmp_path / "claude"
    now = datetime.datetime(2026, 11, 29, 0, 0, 1, tzinfo=payg_budget.JST)
    after = now + datetime.timedelta(seconds=1)
    session_id = "same-claude-session"
    active = home / "projects" / "legacy" / f"{session_id}.jsonl"
    copy = home / "projects" / "copy" / f"{session_id}.jsonl"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        state_root=state,
        claude_connection="payg",
    )
    stamp = after.timestamp()
    os.utime(session_registry.registry_directory(state) / f"{session_id}.json", (stamp, stamp))

    def response(identity: str, moment: datetime.datetime, model: str, output: int) -> dict:
        return {
            "type": "assistant",
            "timestamp": moment.isoformat(),
            "message": {"id": identity, "model": model, "usage": {"output_tokens": output}},
        }

    legacy_rows = [
        response("known", now, "claude-opus-5-5", 50_000),
        response("unknown", after, "fixture-unknown-model", 1_000),
    ]
    weekly_rows = [
        response("known" if same_response else "independent", now, "claude-opus-5-5", 50_000),
        {"type": "cost-state", "timestamp": after.isoformat(), "totalCostUSD": 1},
    ]

    def write(path: pathlib.Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        os.utime(path, (stamp, stamp))

    def total() -> float:
        return payg_budget.weekly_payg_spend_usd("claude", now=now, state_root=state)

    write(active, legacy_rows)
    assert total() == 1
    write(copy, weekly_rows)
    assert session_cost_records.estimate_detail_cost("claude", copy, weekly_rows, include_descendants=False)["known_usd"] == 1
    assert total() == (1 if same_response else 2)
    assert payg_budget.check_payg_budget("claude", "1.5", now=now).allowed is same_response


def test_unchanged_records_are_not_parsed_again(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """変わらない記録は週次の明細を再利用して読み直さず、追記した記録だけを読み直す。  pyfltr: allow-comment"""
    state = tmp_path / "state"
    home = tmp_path / "claude"
    now = datetime.datetime(2026, 11, 29, 0, 0, 1, tzinfo=payg_budget.JST)
    stamp = (now + datetime.timedelta(seconds=1)).timestamp()
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    paths = {}
    for number in range(2):
        session_id = f"cached-session-{number}"
        legacy_registry.publish(
            session_id,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd=str(tmp_path),
            state_root=state,
            claude_connection="payg",
        )
        os.utime(session_registry.registry_directory(state) / f"{session_id}.json", (stamp, stamp))
        paths[number] = home / "projects" / "work" / f"{session_id}.jsonl"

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
        return payg_budget.weekly_payg_spend_usd("claude", now=now, state_root=state)

    first = total()
    assert first > 0 and len(read) == 2
    read.clear()
    assert total() == first
    assert read == []
    write(paths[0], response("second-0"), stamp + 1)
    assert total() == pytest.approx(first * 3 / 2)
    assert read == [paths[0].resolve()]


def test_two_code_versions_do_not_discard_each_others_index(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """更新をまたいで2つの版が交互に集計しても、版ごとの初回の後は変わらない記録を読まない。  pyfltr: allow-comment"""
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
        return payg_ledgers.record_ledgers(
            "claude", {record: record}, start, start + datetime.timedelta(days=7), state_root=tmp_path
        )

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
    assert not indexes["a"].exists() and indexes["b"].exists(), "使われなくなった版の索引が残った"


def _gemini_records(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, records: dict[str, list[dict]]) -> None:
    monkeypatch.setattr(
        payg_budget.session_record_paths,
        "payg_record_paths",
        lambda _engine: [(name, tmp_path / f"{name}.jsonl") for name in records],
    )
    monkeypatch.setattr(payg_budget.payg_ledgers, "read_record", lambda path: (records[path.stem], True))
    monkeypatch.setattr(payg_budget.session_registry, "registry_directory", lambda: tmp_path / "registry")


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


def test_gemini_models_rereads_only_changed_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, agents_server_isolation: object
) -> None:
    del agents_server_isolation
    record = tmp_path / "priced.jsonl"
    registry = tmp_path / "registry"
    registry.mkdir()
    entry = registry / "unrecorded.json"
    released = {
        "version": 3,
        "session_id": "unrecorded",
        "released_reason": sorted(session_registry_records.RELEASE_REASONS)[0],
        "updated_at": "2026-12-14T01:00:00+00:00",
    }
    entry.write_text(json.dumps(released), encoding="utf-8")
    record.write_text(json.dumps(_RESPONSE) + "\n", encoding="utf-8")
    monkeypatch.setattr(payg_budget.session_record_paths, "payg_record_paths", lambda _engine: [("priced", record)])
    monkeypatch.setattr(payg_budget.session_registry, "registry_directory", lambda _root=None: registry)
    monkeypatch.setattr(payg_budget, "_unchanged_files", {})
    read: list[str] = []
    read_record, resolve = payg_budget.payg_ledgers.read_record, payg_budget.session_registry.resolve

    def counting_record(path: pathlib.Path) -> tuple[list[dict], bool]:
        read.append(path.stem)
        return read_record(path)

    def counting_resolve(session_id: str, **kwargs: typing.Any) -> object:
        read.append(session_id)
        return resolve(session_id, **kwargs)

    monkeypatch.setattr(payg_budget.payg_ledgers, "read_record", counting_record)
    monkeypatch.setattr(payg_budget.session_registry, "resolve", counting_resolve)

    assert payg_budget.gemini_models() == payg_budget.gemini_models() == (frozenset({"gemini-4-neon"}), "")
    assert read == ["priced", "unrecorded"]

    with record.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**_RESPONSE, "usage": {}}) + "\n")
    entry.write_text(json.dumps({**released, "turn_seq": 2}), encoding="utf-8")
    assert payg_budget.gemini_models()[1] == "agyの記録に、使用量か単価を読めない応答があります。"
    assert read == ["priced", "unrecorded"] * 2


@pytest.mark.parametrize("kind", ("registration", "record"))
def test_a_file_that_failed_to_open_once_is_read_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, agents_server_isolation: object, kind: str
) -> None:
    """一時的な失敗が残ると、変わらないファイルの使用額が少なく出続ける。  pyfltr: allow-comment"""
    del agents_server_isolation
    path = tmp_path / "ended.json"
    released = {
        "version": 3,
        "session_id": "ended",
        "released_reason": sorted(session_registry_records.RELEASE_REASONS)[0],
        "updated_at": "2026-12-14T01:00:00+00:00",
    }
    path.write_text(json.dumps(released if kind == "registration" else _RESPONSE) + "\n", encoding="utf-8")
    monkeypatch.setattr(payg_budget.session_record_paths, "payg_record_paths", lambda _engine: [("ended", path)])
    monkeypatch.setattr(payg_budget.session_registry, "registry_directory", lambda _root=None: tmp_path)
    monkeypatch.setattr(payg_budget, "_unchanged_files", {})
    opened: list[pathlib.Path] = []
    real_open = pathlib.Path.open

    def failing_once(self: pathlib.Path, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        if self == path:
            opened.append(self)
            if len(opened) == 1:
                raise OSError(24, "Too many open files")
        return real_open(self, *args, **kwargs)

    def read_text(self: pathlib.Path, **_: typing.Any) -> str:
        with self.open(encoding="utf-8") as handle:
            return handle.read()

    monkeypatch.setattr(pathlib.Path, "open", failing_once)
    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    if kind == "registration":
        read = [payg_budget._registration(path, None).readable for _ in range(3)]
        assert read == [False, True, True]
    else:
        read_models = [
            payg_budget._read_unless_unchanged(path, lambda: payg_budget._gemini_record_models(path)) for _ in range(3)
        ]
        assert read_models == [set(), {"gemini-4-neon"}, {"gemini-4-neon"}]
    assert len(opened) == 2


def test_a_payg_session_that_ended_without_usage_is_noticed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, agents_server_isolation: object
) -> None:
    del agents_server_isolation
    record = tmp_path / "priced.jsonl"
    record.write_text(json.dumps(_RESPONSE) + "\n", encoding="utf-8")
    entry = tmp_path / "registry" / "running.json"
    entry.parent.mkdir()
    entry.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(payg_budget.session_record_paths, "payg_record_paths", lambda _engine: [("priced", record)])
    monkeypatch.setattr(payg_budget.session_registry, "registry_directory", lambda _root=None: entry.parent)
    monkeypatch.setattr(payg_budget, "_unchanged_files", {})
    info = types.SimpleNamespace(engine="agy", gemini_connection="payg", claude_connection=None, codex_model_provider=None)
    found = session_registry.Resolution.TERMINAL
    phase = session_registry.Phase.RUNNING
    monkeypatch.setattr(
        payg_budget.session_registry,
        "resolve",
        lambda _session, **_: types.SimpleNamespace(state=found, resume_info=info, phase=phase),
    )
    assert payg_budget.gemini_models() == (frozenset({"gemini-4-neon"}), "")

    # 終了の推定はプロセスの生死だけで変わり、登録簿のファイルは変わらない。  pyfltr: allow-comment
    phase = session_registry.Phase.INFERRED_END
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
        ({"used_usd": 0.00001}, False, {"usage_state": "positive"}),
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


@pytest.mark.parametrize(
    "case",
    [
        "zero",
        "no_sessions",
        "unreadable_registry",
        "missing_registry",
        "unknown",
        "empty",
        "broken",
        "invalid",
        "missing",
        "past",
        "absent",
    ],
)
def test_weekly_zero_needs_priced_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    state = tmp_path / "state"
    home = tmp_path / "claude"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    if case == "no_sessions":
        legacy_registry.publish(
            "subscription-only",
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            engine="claude",
            cwd=str(tmp_path),
            state_root=state,
            claude_connection="subscription",
        )
    elif case == "unreadable_registry":
        registry_dir = session_registry.registry_directory(state)
        registry_dir.mkdir(parents=True)
        (registry_dir / "corrupt-session.json").write_text("{bad}\n", encoding="utf-8")
    elif case != "missing_registry":
        for name in ("measured", "peer") if case in ("past", "absent") else ("measured",):
            legacy_registry.publish(
                name,
                state=legacy_registry.PublicationState.PENDING_RUNNING,
                engine="claude",
                cwd=str(tmp_path),
                state_root=state,
                claude_connection="payg",
            )
    path = home / "projects" / "work" / "measured.jsonl"
    path.parent.mkdir(parents=True)
    now = datetime.datetime.now(datetime.UTC)
    message = {"model": "unknown" if case == "unknown" else "claude-opus-5-5", "usage": {"output_tokens": 0}}
    entry = {"type": "assistant", "timestamp": now.isoformat(), "message": message}
    text = json.dumps(entry if case != "empty" else {}) + "\n"
    if case == "broken":
        text += "{bad}\n"
    if case in ("invalid", "missing"):
        message["usage"] = {"output_tokens": "invalid"} if case == "invalid" else {}
        text += json.dumps(entry) + "\n"
    path.write_text(text, encoding="utf-8")
    if case == "past":
        entry["timestamp"] = (now - datetime.timedelta(days=10)).isoformat()
        path.with_name("peer.jsonl").write_text(json.dumps(entry), encoding="utf-8")
    for _ in range(2):
        status = payg_budget.check_payg_budget("claude", "0", include_usage_when_disabled=True)
        assert status.used_usd == 0 and not status.allowed
        assert status.usage_measured == (case in ("zero", "no_sessions", "past"))

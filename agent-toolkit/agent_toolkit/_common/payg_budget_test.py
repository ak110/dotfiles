from __future__ import annotations

import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit._common import payg_budget, session_registry, state_paths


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


def test_week_start_jst_is_monday_midnight() -> None:
    sunday = datetime.datetime(2026, 12, 6, 23, 30, tzinfo=payg_budget.JST)
    start = payg_budget.week_start_jst(sunday)
    assert start == datetime.datetime(2026, 11, 30, 0, 0, tzinfo=payg_budget.JST)


def test_check_payg_budget_zero_skips_spend_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_scan(_engine: str, **_kwargs: object) -> float:
        nonlocal called
        called = True
        return 999.0

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", fail_scan)
    status = payg_budget.check_payg_budget("claude", "0")
    assert not called
    assert not status.allowed
    assert status.budget_usd == 0.0
    assert status.used_usd == 0.0


def test_check_payg_budget_enforces_limit_and_unlimited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda _engine, **_kwargs: 25.0)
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


def _record(
    engine: str, *, claude_connection: str | None = None, codex_model_provider: str | None = None
) -> session_registry.ResumeInfo:
    return session_registry.ResumeInfo(
        engine=engine,
        cwd="/work",
        model=None,
        effort=None,
        model_type=None,
        launch_kind="delegate",
        turn_seq=1,
        status="completed",
        claude_connection=claude_connection,
        codex_model_provider=codex_model_provider,
    )


def test_payg_records_are_counted_only_for_their_own_product() -> None:
    claude_payg = _record("claude", claude_connection="payg")
    codex_payg = _record("codex", codex_model_provider="my-payg")
    for engine, record, counted in (
        ("claude", claude_payg, True),
        ("claude", codex_payg, False),
        ("codex", codex_payg, True),
        ("codex", claude_payg, False),
    ):
        assert payg_budget._is_payg_record(record, engine=engine, codex_payg_provider="my-payg") is counted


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
    start = datetime.datetime(2026, 11, 29, 15, tzinfo=datetime.UTC)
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
        session_registry.publish(
            name,
            state=session_registry.PublicationState.PENDING_RUNNING,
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


@pytest.mark.parametrize("active_copy", ["prefix", "identical"])
def test_codex_archived_copy_keeps_this_week_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, active_copy: str
) -> None:
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    start = datetime.datetime(2026, 11, 30, tzinfo=payg_budget.JST)
    before, now = (start + datetime.timedelta(seconds=offset) for offset in (-1, 1))
    session_id = "01a227d1-ed98-7000-8000-000000000000"
    logfile = f"rollout-2026-11-29T23-59-59-{session_id}.jsonl"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.PENDING_RUNNING,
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
    active = codex / "sessions" / "2026" / "11" / "29" / logfile
    archived = codex / "archived_sessions" / logfile
    for path, content in ((active, prefix if active_copy == "prefix" else entries), (archived, entries)):
        path.parent.mkdir(parents=True)
        path.write_text("\n".join(map(json.dumps, content)), encoding="utf-8")
        os.utime(path, (before.timestamp(), before.timestamp()))
    status = payg_budget.check_payg_budget("codex", "1", now=now, codex_payg_provider="test")
    assert status.used_usd == 1.0
    assert not status.allowed

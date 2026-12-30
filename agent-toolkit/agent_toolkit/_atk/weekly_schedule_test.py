import argparse
import datetime
import time
import types
import zoneinfo
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._atk import (
    config_settings,
    publisher,
    research_sources,
    run_skill,
    run_skill_batch,
    run_skill_batch_failures,
    run_skill_batch_hook,
    run_skill_batch_targets,
    run_skill_state,
    run_skill_weekly,
    weekly_account,
    weekly_command,
    weekly_schedule,
)
from agent_toolkit._atk.config_sharing_test import _Hosts
from agent_toolkit._atk.wi import notices
from agent_toolkit._common import (
    private_notes,
    session_activity,
    session_review,
    usage_observation,
    usage_settings,
    weekly_work,
)
from agent_toolkit._testing import git_repository

_JST = zoneinfo.ZoneInfo("Asia/Tokyo")
_DAY = 24 * 60 * 60
_CONFIRM_ACCOUNT = weekly_account.confirm_current_account
_RESULT_MODES = [mode for mode, work in weekly_work.DEFINITIONS.items() if work.require_saved_result]
_REPO = "github.com/test/package"


@pytest.fixture(name="tokyo")
def _tokyo(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _at(year, month, day, hour, minute=0):
    return datetime.datetime(year, month, day, hour, minute, tzinfo=_JST).timestamp()


@pytest.fixture(name="weekly")
def _weekly(monkeypatch, tmp_path, tokyo):
    del tokyo
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_AUTO_START", "true")
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(run_skill_batch_failures, "plugin_repository", lambda: _REPO)
    monkeypatch.setattr(
        run_skill_weekly.config_settings, "repository_settings", lambda **_args: {_REPO: {"path": str(tmp_path)}}
    )
    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", lambda *_args: True)
    monkeypatch.setattr(
        weekly_schedule,
        "_reset_times",
        lambda now: (weekly_schedule.slot_start(weekly_schedule.latest_slot(now)) - datetime.timedelta(hours=12),),
    )
    monkeypatch.setattr(weekly_command, "_refresh_reset", lambda _now: None)
    monkeypatch.setattr(weekly_account, "confirm_current_account", lambda: True)
    state: dict[str, Any] = {"calls": [], "save": True, "code": 0}

    monkeypatch.setattr(
        weekly_schedule, "committed_result", lambda _mode, slot, *, run_id=None: weekly_schedule.saved_slot(slot) is not None
    )

    def execute(args):
        args.run_id = getattr(args, "run_id", "run-1")
        state["calls"].append(args.weekly_slot)
        if state["save"]:
            _save_result(args.weekly_slot)
        return state["code"]

    monkeypatch.setattr(run_skill, "_dispatch_once", execute)
    return state


def _save_result(slot):
    notes = private_notes.default_private_notes()
    day = max(weekly_schedule.parse_slot_id(slot)[1], datetime.date(2026, 11, 22))
    path = notes / str(day.year) / f"{day.month:02d}" / f"{day:%Y%m%d}-060000-{len(list(notes.rglob('*.md'))) + 1:03d}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: uwi\nsource: run-skill\nweekly_slot: {slot}\n---\n\n## 質問\n\n結果\n", encoding="utf-8")
    return path


def _clock(monkeypatch, value):
    monkeypatch.setattr("time.time", lambda: value)


def _due(now):
    return [work for work in weekly_schedule.WORKS if run_skill_weekly.weekly_auto_start_due(work, now=now)]


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        ((2026, 11, 22, 13, 59), datetime.date(2026, 11, 15)),
        ((2026, 11, 22, 14, 0), datetime.date(2026, 11, 22)),
        ((2026, 11, 28, 23, 59), datetime.date(2026, 11, 22)),
        ((2026, 11, 29, 9, 0), datetime.date(2026, 11, 22)),
    ],
)
def test_latest_slot_starts_at_sunday_14_local_time(tokyo, moment, expected):
    del tokyo
    now = datetime.datetime.fromtimestamp(_at(*moment), datetime.UTC)
    assert weekly_schedule.latest_slot(now) == expected


def test_scheduled_slot_uses_utc_elapsed_time_and_keeps_distinct_dst_weeks(monkeypatch):
    tz = zoneinfo.ZoneInfo("America/New_York")
    starts = [datetime.datetime(2026, 11, day, 4, 30, tzinfo=datetime.UTC) for day in (1, 8)]
    assert [start.astimezone(tz).weekday() for start in starts] == [6, 5]
    for start in starts:
        reset = start - datetime.timedelta(hours=12)
        monkeypatch.setattr(
            weekly_schedule, "_reset_times", lambda _now, value=reset: (value, value - datetime.timedelta(days=7))
        )
        assert weekly_schedule.latest_scheduled_slot(start) == start
        before = start - datetime.timedelta(seconds=1)
        assert weekly_schedule.latest_scheduled_slot(before) == start - datetime.timedelta(days=7)
    assert weekly_schedule.slot_id("meta", starts[0]) != weekly_schedule.slot_id("meta", starts[1])


def test_only_next_reset_survives_history_eviction(monkeypatch):
    upcoming = datetime.datetime(2026, 12, 27, 2, tzinfo=datetime.UTC)
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "active"})
    monkeypatch.setattr(
        usage_observation, "claude_weekly_history", lambda *_args, **_kwargs: [{"resets_at": upcoming.timestamp()}]
    )
    start = datetime.datetime(2026, 12, 20, 14, tzinfo=datetime.UTC)
    assert weekly_schedule.latest_scheduled_slot(start - datetime.timedelta(seconds=1)) == start - datetime.timedelta(days=7)
    assert weekly_schedule.latest_scheduled_slot(start) == start


@pytest.mark.parametrize("hours", [167, 169])
def test_schedule_after_usage_rollover_uses_the_actual_prior_reset(monkeypatch, hours):
    old = datetime.datetime(2026, 11, 22, 2, tzinfo=datetime.UTC)
    upcoming = old + datetime.timedelta(hours=hours)
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "active", "contract": "max"})

    def observe(account, *, observed_since):
        assert account == "active"
        assert observed_since < old.timestamp()
        return [
            {"contract": "old-plan", "resets_at": (old + datetime.timedelta(hours=1)).timestamp()},
            {"contract": "max", "resets_at": upcoming.timestamp()},
            {"contract": "max", "resets_at": old.timestamp()},
        ]

    monkeypatch.setattr(usage_observation, "claude_weekly_history", observe)
    start = old + datetime.timedelta(hours=12)
    assert weekly_schedule.latest_scheduled_slot(start - datetime.timedelta(seconds=1)) is None
    assert weekly_schedule.latest_scheduled_slot(start) == start


@pytest.mark.parametrize("days_from_sunday", [0, 3, 6])
@pytest.mark.parametrize("direction", ["automatic-first", "manual-first"])
def test_weekly_completion_alias_covers_the_whole_legacy_interval(monkeypatch, days_from_sunday, direction):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        legacy = datetime.date(2026, 1, 4)
        start = datetime.datetime.combine(legacy + datetime.timedelta(days=days_from_sunday), datetime.time(15), datetime.UTC)
        manual = weekly_schedule.latest_slot(start)
        assert manual == legacy
        if direction == "automatic-first":
            saved, check = weekly_schedule.slot_id("research", start), manual
        else:
            saved, check = weekly_schedule.slot_id("research", manual), start
        _save_result(saved)
        assert weekly_schedule.completed_slot("research", check) == saved
        assert weekly_schedule.completed_slot("research", check + datetime.timedelta(days=7)) is None
    finally:
        monkeypatch.undo()
        time.tzset()


def test_latest_observation_controls_start_after_a_reset_correction(monkeypatch, tmp_path):
    first = datetime.datetime(2026, 1, 9, 2, tzinfo=datetime.UTC)
    corrected = first + datetime.timedelta(hours=1)
    _clock(monkeypatch, first.timestamp())
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _engine: {"account": "active", "contract": "max"})
    last = first.timestamp() - 30
    windows = [
        usage_observation.QuotaWindow("claude", "active", "weekly_all", 15, reset.timestamp(), last + index, contract="max")
        for index, reset in enumerate((first, corrected))
    ]
    for window in windows:
        usage_observation.observe([window])
    assert weekly_schedule.latest_scheduled_slot(first + datetime.timedelta(hours=12, minutes=30)) is None
    assert weekly_schedule.latest_scheduled_slot(corrected + datetime.timedelta(hours=12)) == corrected + datetime.timedelta(
        hours=12
    )


def test_manual_week_does_not_repeat_dynamic_result_when_observation_is_missing(tokyo):
    _save_result("research@u2026-11-30")
    assert weekly_schedule.completed_slot("research", datetime.date(2026, 11, 29)) == "research@u2026-11-30"
    assert weekly_schedule.completed_slot("research", datetime.date(2026, 12, 6)) is None


def test_legacy_sunday_result_does_not_complete_two_dynamic_dst_weeks(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        _save_result("research@2026-11-01")
        early = datetime.datetime(2026, 11, 1, 4, 30, tzinfo=datetime.UTC)
        late = datetime.datetime(2026, 11, 8, 4, 30, tzinfo=datetime.UTC)
        assert weekly_schedule.completed_slot("research", early) == "research@2026-11-01"
        assert weekly_schedule.completed_slot("research", late) is None
    finally:
        monkeypatch.undo()
        time.tzset()


def test_due_does_not_start_when_authentication_cannot_be_confirmed(weekly, monkeypatch):
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    assert _due(now) == ["meta", "research"]
    monkeypatch.setattr(weekly_account, "confirm_current_account", lambda: False)
    assert weekly_command.run_due() == 1
    assert weekly["calls"] == []


def test_due_rechecks_week_after_the_account_changes(weekly, monkeypatch):
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    assert _due(now) == ["meta", "research"]

    def change_account():
        monkeypatch.setattr(weekly_schedule, "_reset_times", lambda _now: ())
        return True

    monkeypatch.setattr(weekly_account, "confirm_current_account", change_account)
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == []


def test_no_matching_claude_account_does_not_schedule_inherited_observations(monkeypatch):
    monkeypatch.setattr(weekly_schedule.usage_settings, "read_metadata", lambda _engine: {})
    assert weekly_schedule.latest_scheduled_slot(datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)) is None


def test_before_sunday_14_does_not_start_new_slot_when_previous_completed(weekly, monkeypatch):
    _save_result("meta@2026-11-15")
    _save_result("research@2026-11-15")
    now = _at(2026, 11, 22, 13, 59)
    _clock(monkeypatch, now)
    assert not _due(now)
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == []


def test_before_sunday_14_catches_up_only_previous_incomplete_slot(weekly, monkeypatch):
    _save_result("meta@2026-11-15")
    now = _at(2026, 11, 22, 13, 0)
    _clock(monkeypatch, now)
    assert _due(now) == ["research"]
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == ["research@2026-11-15"]
    assert not _due(now)


def test_after_sunday_14_starts_each_work_once(weekly, monkeypatch):
    now = _at(2026, 11, 22, 14, 5)
    _clock(monkeypatch, now)
    assert _due(now) == ["meta", "research"]
    assert weekly_command.run_due() == 0
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == ["meta@2026-11-22", "research@2026-11-22"]


def test_failed_save_is_retried_by_next_judgment(weekly, monkeypatch):
    now = _at(2026, 11, 22, 14, 5)
    _clock(monkeypatch, now)
    weekly["save"] = False
    weekly["code"] = 1
    weekly_command.run_due()
    assert weekly["calls"] == ["meta@2026-11-22", "research@2026-11-22"]
    weekly["save"] = True
    weekly["code"] = 0
    record = weekly_schedule.read_record("meta")
    record.pop("failure_key")
    weekly_schedule.write_record("meta", record)
    later = now + 60
    _clock(monkeypatch, later)
    assert _due(later) == ["meta", "research"]
    weekly_command.run_due()
    assert weekly["calls"][2:] == ["meta@2026-11-22", "research@2026-11-22"]
    assert not _due(later)


def test_interrupted_before_save_is_retried(weekly, monkeypatch):
    del weekly
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    for work in weekly_schedule.WORKS:
        weekly_schedule.write_record(work, {"slot": f"{work}@2026-11-22", "started_at": "2026-11-22T06:00:00+00:00"})
    assert _due(now) == ["meta", "research"]


def test_stopped_right_after_save_does_not_rerun_slot(weekly, monkeypatch):
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    for work in weekly_schedule.WORKS:
        weekly_schedule.write_record(work, {"slot": f"{work}@2026-11-22", "started_at": "2026-11-22T06:00:00+00:00"})
        _save_result(f"{work}@2026-11-22")
    research_sources.pending_path().parent.mkdir(parents=True, exist_ok=True)
    session_review.write(
        research_sources.pending_path(),
        {"slot": "research@2026-11-22", "positions": {"changelog:codex": "2026-11-21T00:00:00+00:00"}, "user_ids": {}},
    )
    assert not _due(now)
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == []
    assert research_sources.load_state()["positions"] == {"changelog:codex": "2026-11-21T00:00:00+00:00"}
    assert not research_sources.pending_path().exists()


def test_missed_slots_run_only_latest_once(weekly, monkeypatch):
    _save_result("meta@2026-11-01")
    _save_result("research@2026-11-01")
    now = _at(2026, 11, 24, 9)
    _clock(monkeypatch, now)
    weekly_command.run_due()
    weekly_command.run_due()
    assert weekly["calls"] == ["meta@2026-11-22", "research@2026-11-22"]


@pytest.mark.parametrize(
    ("setting", "value", "expected"),
    [
        ("WEEKLY_META_AUTO_START", "false", ["research"]),
        ("SESSION_REVIEW_AUTO_START", "false", ["research"]),
        ("WEEKLY_RESEARCH_AUTO_START", "false", ["meta"]),
    ],
)
def test_disabled_work_does_not_start(weekly, monkeypatch, setting, value, expected):
    del weekly
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{setting}", value)
    now = _at(2026, 11, 22, 15)
    assert _due(now) == expected


@pytest.mark.parametrize("publishing", [True, False])
def test_only_the_publishing_place_starts_the_enabled_works(weekly, monkeypatch, capsys, publishing):
    here = publisher.Publisher("here", "test", "Linux")
    owner = here if publishing else publisher.Publisher("elsewhere", "test", "Linux")
    monkeypatch.setattr(publisher, "here", lambda: here)
    monkeypatch.setattr(publisher, "registered", lambda: [owner])
    _clock(monkeypatch, _at(2026, 11, 22, 15))
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == (["meta@2026-11-22", "research@2026-11-22"] if publishing else [])
    assert ("公開担当の端末（test@elsewhere (Linux)）だけ" in capsys.readouterr().out) is not publishing


@pytest.mark.parametrize("change", ["disabled", "publisher", "completed", "nothing", "offline"])
def test_a_due_work_is_judged_again_with_the_changes_of_other_places(weekly, monkeypatch, tmp_path, change):
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_AUTO_START")
    hosts = _Hosts(tmp_path, monkeypatch)
    here = publisher.Publisher("a", "test", "Linux")
    monkeypatch.setattr(publisher, "here", lambda: here)
    hosts.use("a")
    moment = _at(2026, 11, 22, 15)
    _clock(monkeypatch, moment)
    other = hosts.notes["b"]
    if change in ("disabled", "offline"):
        (other / config_settings.SHARED_SETTINGS_FILENAME).write_text('{"weekly_meta_auto_start": "false"}', encoding="utf-8")
    elif change == "publisher":
        (other / "atk-repository-publishers").mkdir()
        (other / "atk-repository-publishers" / "00.json").write_text(
            '{"host": "b", "user": "test", "system": "Linux"}', encoding="utf-8"
        )
    elif change == "completed":
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(other))
        _save_result("meta@2026-11-22")
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(hosts.notes["a"]))
    if change != "nothing":
        git_repository.commit_all(other, "change elsewhere")
        git_repository.run_git(other, "push")
    if change == "offline":
        (tmp_path / "notes.git").rename(tmp_path / "unreachable.git")
    assert _due(moment) == ["meta"], "取り込む前の内容では期日に当たる"
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == (["meta@2026-11-22"] if change in ("nothing", "offline") else [])


def test_a_judgment_without_a_due_work_does_not_contact_the_remote(weekly, monkeypatch):
    pulls = []
    monkeypatch.setattr(run_skill_weekly, "_receive_latest", lambda: pulls.append(True) or True)
    _clock(monkeypatch, _at(2026, 11, 22, 15))
    weekly_command.run_due()
    assert weekly["calls"] == ["meta@2026-11-22", "research@2026-11-22"] and len(pulls) == 2
    weekly_command.run_due()
    assert len(pulls) == 2


def test_research_is_disabled_by_default(tokyo, monkeypatch):
    del tokyo
    monkeypatch.setattr(session_activity, "living_root_session_ids", frozenset)
    monkeypatch.setattr(weekly_schedule, "latest_scheduled_slot", lambda now: now)
    now = _at(2026, 11, 22, 15)
    assert _due(now) == ["meta"]


def test_research_failure_is_reported_once_after_consecutive_failures(weekly, monkeypatch):
    reports = []

    def save(*_args, **kwargs):
        reports.append(kwargs)
        return ["r.md"]

    monkeypatch.setattr(run_skill_batch.add, "add_entries", save)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_META_AUTO_START", "false")
    weekly["save"] = False
    weekly["code"] = 1
    now = _at(2026, 11, 22, 15)
    for attempt, moment in enumerate((now, now + 60, now + 60 + _DAY)):
        if attempt == 2:
            assert not _due(moment - 1)
        _clock(monkeypatch, moment)
        assert _due(moment) == ["research"]
        weekly_command.run_due()
    assert weekly["calls"] == ["research@2026-11-22"] * 3
    assert len(reports) == 1
    assert reports[0]["scope"] == session_review.RESEARCH_SCOPE
    assert "run_skill_report: true" in reports[0]["messages"][0]
    message = reports[0]["messages"][0]
    assert "## " not in message, "報告の本文は枠の見出しを持たない"
    _, title, summary, *_ = message.split("\n\n")
    assert "外部情報の調査" in title and "2回続けて失敗" in title
    assert "週次の予定で`atk run-skill`が起動" in summary
    assert "正常に終了しませんでした" in summary and "1日1回、自動で再実行" in summary
    assert "最新回を手動で実行する場合: `atk run-skill --args research review-session`" in message
    assert reports[0]["question_type"] == "report"
    assert weekly_schedule.read_record("research")["failures"] == 3
    weekly["save"] = True
    weekly["code"] = 0
    _clock(monkeypatch, now + 60 + 2 * _DAY)
    weekly_command.run_due()
    assert weekly["calls"] == ["research@2026-11-22"] * 4
    assert not _due(now + 60 + 2 * _DAY)
    assert len(reports) == 1


def test_research_failed_in_last_hours_is_retried_by_next_judgment(weekly, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_META_AUTO_START", "false")
    weekly["save"] = False
    weekly["code"] = 1
    now = _at(2026, 11, 29, 13, 50)
    _clock(monkeypatch, now)
    weekly_command.run_due()
    weekly["save"] = True
    weekly["code"] = 0
    _clock(monkeypatch, now + 60)
    assert _due(now + 60) == ["research"]
    weekly_command.run_due()
    assert weekly["calls"] == ["research@2026-11-22", "research@2026-11-22"]


def _hook_launch(monkeypatch, tmp_path):
    launched = []

    def spawn(argv, **kwargs):
        launched.append((argv, kwargs["env"]))
        return types.SimpleNamespace(pid=None)

    monkeypatch.setattr(run_skill_weekly.repo, "resolve_repo_id_or_raise", lambda *args, **kwargs: _REPO)
    monkeypatch.setattr(session_activity, "host_process", object)
    monkeypatch.setattr(run_skill_batch_hook.windows_job, "start_independent_process", spawn)
    run_skill_batch_hook.hook_request(
        {"hook_event_name": "SessionStart", "session_id": "main", "cwd": str(tmp_path)}, host="claude"
    )
    for argv, env in launched:
        monkeypatch.setenv(session_review.LAUNCH_ENV, env[session_review.LAUNCH_ENV])
        parser = argparse.ArgumentParser()
        run_skill.build_parser(parser)
        run_skill.dispatch(parser.parse_args(argv[argv.index("run-skill") + 1 :]))
    return [argv[argv.index("--args") + 1] for argv, _env in launched]


@pytest.mark.parametrize(
    ("settings", "expected_launch", "expected_calls"),
    [
        ({"SESSION_REVIEW_AUTO_START": "false"}, ["research"], ["research@2026-11-22"]),
        ({"SESSION_REVIEW_AUTO_START": "false", "WEEKLY_RESEARCH_AUTO_START": "false"}, [], []),
        ({"WEEKLY_META_AUTO_START": "false"}, ["research"], ["research@2026-11-22"]),
        ({}, ["meta"], ["meta@2026-11-22"]),
    ],
)
def test_session_hook_uses_same_judgment_as_serve(weekly, monkeypatch, tmp_path, settings, expected_launch, expected_calls):
    for key, value in settings.items():
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key}", value)
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    due = _due(now)
    assert _hook_launch(monkeypatch, tmp_path) == expected_launch
    assert weekly["calls"] == expected_calls
    assert expected_launch == due[:1]


@pytest.mark.parametrize("cause", ["path", "account"])
def test_reviews_start_while_weekly_work_cannot(weekly, monkeypatch, tmp_path, cause):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_AUTO_START", "false")
    reports = []
    if cause == "path":
        monkeypatch.setattr(run_skill_weekly.config_settings, "repository_settings", lambda **_args: {_REPO: {}})
        monkeypatch.setattr(run_skill_batch_targets, "batch_work_dir", Mock(side_effect=ValueError("作業場所なし")))
        monkeypatch.setattr(
            run_skill_batch_failures, "save_failure_report", lambda _key, message: reports.append(message()) or True
        )
    else:
        monkeypatch.setattr(weekly_account, "confirm_current_account", lambda: False)
    monkeypatch.setattr(run_skill_batch_failures, "lines_due", lambda **_args: True)
    monkeypatch.setattr(run_skill_batch, "_run_batches", lambda *_args, **_kwargs: session_review.launch_result() or 0)
    launches = []
    for minute in range(4):
        _clock(monkeypatch, _at(2026, 11, 22, 15, minute))
        monkeypatch.delenv(session_review.LAUNCH_ENV, raising=False)
        launches += _hook_launch(monkeypatch, tmp_path)
    assert weekly["calls"] == []
    assert launches == (["meta", "batch", "batch", "batch"] if cause == "path" else ["meta", "batch"] * 2)
    assert len(reports) == (cause == "path") and all("`atk config repos` で登録する" in report for report in reports)


def test_legacy_meta_record_is_migrated_without_interval_judgment(weekly, monkeypatch):
    del weekly
    legacy = session_review.directory() / weekly_schedule.LEGACY_META_RECORD
    legacy.parent.mkdir(parents=True, exist_ok=True)
    session_review.write(legacy, {"started_at": "2026-11-22T05:30:00+00:00"})
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    assert "meta" in _due(now)
    assert not legacy.exists()
    assert weekly_schedule.read_record("meta") == {"started_at": "2026-11-22T05:30:00+00:00"}


@pytest.mark.parametrize("mode", _RESULT_MODES)
def test_new_weekly_work_retries_missing_uwi_and_finishes_with_saved_uwi(weekly, monkeypatch, mode):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_META_AUTO_START", "false")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_AUTO_START", "false")
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    assert not _due(now)
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_WEEKLY_{mode.upper().replace('-', '_')}_AUTO_START", "true")
    reports = []
    monkeypatch.setattr(run_skill_batch.add, "add_entries", lambda *_args, **kwargs: reports.append(kwargs))
    weekly["save"] = False
    for moment in (now, now + 60, now + 60 + _DAY):
        _clock(monkeypatch, moment)
        assert _due(moment) == [mode]
        assert weekly_command.run_due() == 1
        _clock(monkeypatch, moment + 120)
    assert not _due(now + 120 + _DAY)
    _clock(monkeypatch, now + 60 + 2 * _DAY)
    identifier = f"{mode}@2026-11-22"
    assert weekly["calls"] == [identifier] * 3
    assert len(reports) == 1
    assert reports[0]["scope"] == f"agent-toolkit:review-session {mode}"
    assert weekly_schedule.read_record(mode)["failure_stage"] == "result-uwi"

    weekly["save"] = True
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == [identifier] * 4
    assert weekly_command.run_due() == 0
    assert weekly["calls"] == [identifier] * 4


@pytest.mark.parametrize("saved", [False, True])
def test_manual_failure_identifies_its_trigger(weekly, monkeypatch, tmp_path, saved):
    _clock(monkeypatch, _at(2026, 11, 22, 15))
    weekly.update(save=False, code=1)
    reports = []
    monkeypatch.setattr(run_skill_batch.add, "add_entries", lambda *_args, **kwargs: reports.append(kwargs))
    parser = argparse.ArgumentParser()
    run_skill.build_parser(parser)
    for save in (False, saved):
        weekly["save"] = save
        assert run_skill.dispatch(parser.parse_args(["--args", "research", "--work-dir", str(tmp_path), "review-session"])) == 1
    message = reports[0]["messages"][0]
    assert "手動で`atk run-skill`が起動" in message
    assert "正常に終了しませんでした" in message and "結果を確認できない場合" in message
    assert "届いていません" not in message


@pytest.mark.parametrize("mode", _RESULT_MODES)
@pytest.mark.parametrize("resume", [False, True])
def test_new_weekly_work_manual_and_resume_use_weekly_slot(weekly, monkeypatch, tmp_path, mode, resume):
    now = _at(2026, 11, 22, 15)
    _clock(monkeypatch, now)
    identifier = f"{mode}@2026-11-22"
    parser = argparse.ArgumentParser()
    run_skill.build_parser(parser)
    if resume:
        weekly_schedule.write_record(mode, {"slot": identifier})
        record = types.SimpleNamespace(
            input=types.SimpleNamespace(
                skill="review-session", arguments=mode, batch_manifest=None, target_repo=_REPO, run_id="run-1"
            ),
            status="interrupted",
            weekly_slot=identifier,
            work_dir=tmp_path,
            remaining=60,
            isolated_private_notes=None,
        )
        monkeypatch.setattr(run_skill_state, "load", lambda _identifier: record)
        argv = ["--resume", "run-1"]
    else:
        argv = ["--args", mode, "--work-dir", str(tmp_path), "review-session"]
    assert run_skill.dispatch(parser.parse_args(argv)) == 0
    assert weekly["calls"] == [identifier]
    assert weekly_schedule.completed_slot(mode, datetime.date(2026, 11, 22))


@pytest.mark.parametrize("mode", _RESULT_MODES)
@pytest.mark.parametrize("new_week", [False, True])
def test_resume_preserves_original_slot_and_tracks_only_current_slot_failures(
    weekly, monkeypatch, tmp_path, mode, new_week, capsys
):
    original = f"{mode}@2026-11-22"
    current = f"{mode}@2026-11-29" if new_week else original
    _clock(monkeypatch, _at(2026, 11, 29 if new_week else 22, 15))
    schedule = {"slot": current, "failures": 0}
    weekly_schedule.write_record(mode, schedule)
    record = types.SimpleNamespace(
        input=types.SimpleNamespace(
            skill="review-session", arguments=mode, batch_manifest=None, target_repo=_REPO, run_id="run-1"
        ),
        status="completed",
        weekly_slot=original,
        work_dir=tmp_path,
        log_path=tmp_path / "run.log",
        remaining=60,
        isolated_private_notes=None,
    )
    monkeypatch.setattr(run_skill_state, "load", lambda _identifier: record)
    reports = []
    monkeypatch.setattr(run_skill_batch.add, "add_entries", lambda *_args, **kwargs: reports.append(kwargs))
    parser = argparse.ArgumentParser()
    run_skill.build_parser(parser)

    weekly["save"] = False
    for code in (0, 2):
        weekly["code"] = code
        assert run_skill.dispatch(parser.parse_args(["--resume", "run-1"])) == (code or 1)
        assert not capsys.readouterr().out
    assert weekly["calls"] == [original, original]
    assert len(reports) == (0 if new_week else 1)

    weekly["code"] = 0
    weekly["save"] = True
    completed: list[str] = []
    monkeypatch.setattr(run_skill_state, "mark_completed", completed.append)
    assert run_skill.dispatch(parser.parse_args(["--resume", "run-1"])) == 0
    assert weekly["calls"] == [original] * 3
    assert completed == ["run-1"]
    if new_week:
        assert weekly_schedule.read_record(mode) == schedule
    else:
        assert weekly_schedule.read_record(mode)["completed_slot"] == original
    assert weekly_schedule.saved_slot(original) is not None
    assert run_skill.dispatch(parser.parse_args(["--resume", "run-1"])) == 0
    assert weekly["calls"] == [original] * 3


@pytest.mark.parametrize("mode", _RESULT_MODES)
def test_resumed_failure_does_not_overwrite_week_started_during_execution(weekly, monkeypatch, tmp_path, mode):
    del weekly
    old = f"{mode}@2026-11-22"
    current = {"slot": f"{mode}@2026-11-29", "failures": 1}
    weekly_schedule.write_record(mode, {"slot": old})
    record = types.SimpleNamespace(
        input=types.SimpleNamespace(
            skill="review-session", arguments=mode, batch_manifest=None, target_repo=_REPO, run_id="run-1"
        ),
        status="interrupted",
        weekly_slot=old,
        work_dir=tmp_path,
        remaining=60,
        isolated_private_notes=None,
    )
    monkeypatch.setattr(run_skill_state, "load", lambda _identifier: record)

    def fail(args):
        assert args.weekly_slot == old
        weekly_schedule.write_record(mode, current)
        return 5

    monkeypatch.setattr(run_skill, "_dispatch_once", fail)
    parser = argparse.ArgumentParser()
    run_skill.build_parser(parser)
    assert run_skill.dispatch(parser.parse_args(["--resume", "run-1"])) == 5
    assert weekly_schedule.read_record(mode) == current


@pytest.mark.parametrize("mode", ["meta", "research"])
@pytest.mark.parametrize("code", [0, 5])
@pytest.mark.parametrize("new_week", [False, True])
def test_resumed_work_without_a_required_result_is_recorded(weekly, monkeypatch, tmp_path, mode, code, new_week):
    _clock(monkeypatch, _at(2026, 11, 29 if new_week else 22, 15))
    slot = f"{mode}@2026-11-22"
    current = {"slot": f"{mode}@2026-11-29" if new_week else slot, "started_at": "2026-11-22T15:00:00+09:00"}
    weekly_schedule.write_record(mode, current)
    record = types.SimpleNamespace(
        input=types.SimpleNamespace(
            skill="review-session", arguments=mode, batch_manifest=None, target_repo=_REPO, run_id="run-1"
        ),
        status="interrupted",
        weekly_slot=slot,
        work_dir=tmp_path,
        remaining=60,
        isolated_private_notes=None,
    )
    monkeypatch.setattr(run_skill_state, "load", lambda _identifier: record)
    committed, reports = [], []
    monkeypatch.setattr(research_sources, "commit_positions", committed.append)
    monkeypatch.setattr(run_skill_batch_failures, "save_failure_report", lambda key, _body: reports.append(key) or True)
    weekly.update(code=code, save=False)
    parser = argparse.ArgumentParser()
    run_skill.build_parser(parser)

    assert run_skill.dispatch(parser.parse_args(["--resume", "run-1"])) == code

    assert weekly["calls"] == [slot]
    saved = weekly_schedule.read_record(mode)
    assert committed == ([slot] if mode == "research" and not code else [])
    if new_week:
        assert saved == current
    elif not code:
        assert saved["completed_slot"] == slot
    else:
        assert "completed_slot" not in saved and saved["failure_stage"] == "execution-5"
    assert len(reports) == int(mode == "meta" and bool(code) and not new_week)


@pytest.mark.parametrize("failure", ["fetch", "reset", "account"])
def test_continued_skips_are_reported_once_until_they_end(weekly, monkeypatch, failure):
    reports = []
    monkeypatch.setattr(weekly_account.add, "add_entries", lambda _notes, **kwargs: reports.append(kwargs))
    healthy = weekly_schedule._reset_times  # noqa: SLF001
    start = _at(2026, 11, 22, 15)

    def unavailable(*_args):
        raise OSError("利用枠を取得できない")

    def judge(seconds, broken):
        _clock(monkeypatch, start + seconds)
        monkeypatch.setattr(
            weekly_command, "_refresh_reset", unavailable if broken and failure == "fetch" else lambda _now: None
        )
        monkeypatch.setattr(weekly_schedule, "_reset_times", (lambda _now: ()) if broken and failure == "reset" else healthy)
        confirm = _CONFIRM_ACCOUNT if broken and failure == "account" else lambda: weekly_account.end_skips() or True
        monkeypatch.setattr(weekly_account, "confirm_current_account", confirm)
        assert weekly_command.run_due() == int(broken)

    monkeypatch.setattr(weekly_account, "subscription_connection", unavailable)
    judge(0, True)
    judge(900, True)
    assert not weekly["calls"]
    if failure != "account":
        judge(1800, False)
        judge(_DAY + 900, True)
        judge(_DAY + 1800, True)
        assert not reports, "復旧した後の見送りを、前の見送りから続いたものとみなさない"
        base = _DAY + 900
    else:
        base = 0
    judge(base + _DAY - 1, True)
    assert not reports
    judge(base + _DAY, True)
    judge(base + _DAY + 900, True)
    (report,) = reports
    assert (report["entry_type"], report["question_type"]) == ("uwi", "report")
    for action in ("atk config usage --refresh", "claude auth status", "atk config set weekly_meta_auto_start false"):
        assert action in report["messages"][0]


@pytest.mark.parametrize("written", [False, True])
def test_skip_report_is_retried_without_duplicates(monkeypatch, capsys, written):
    attempts = []

    def save(notes, *, messages, **_kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            if written:
                month = notes / "2026" / "12"
                month.mkdir(parents=True)
                (month / "20261224-010101-001.md").write_text(messages[0], encoding="utf-8")
            raise OSError("保存できない")

    monkeypatch.setattr(weekly_account.add, "add_entries", save)
    for seconds in (0, 900, _DAY, _DAY + 900, _DAY + 1800):
        _clock(monkeypatch, 1_800_000_000 + seconds)
        weekly_account.skip("合成の見送り")
    assert len(attempts) == (1 if written else 2)
    assert "見送りを報告できない" in capsys.readouterr().err


def test_held_skip_report_is_not_held_twice(monkeypatch):
    attempts = []

    def hold(notes, items, **_kwargs):
        attempts.append(True)
        (notes / notices.DIRECTORY).mkdir(parents=True)
        (notes / notices.DIRECTORY / "held.md").write_text(items[0][1], encoding="utf-8")
        raise OSError("送れない")

    monkeypatch.setattr(notices, "held_here", lambda: True)
    monkeypatch.setattr(notices, "hold", hold)
    for seconds in (0, 900, _DAY, _DAY + 900):
        _clock(monkeypatch, 1_800_000_000 + seconds)
        weekly_account.skip("合成の見送り")
    assert len(attempts) == 1

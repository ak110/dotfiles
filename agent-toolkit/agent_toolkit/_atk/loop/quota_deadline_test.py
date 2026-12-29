from __future__ import annotations

import pathlib
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_records
from agent_toolkit._atk.loop import quota_deadline, selection
from agent_toolkit._atk.loop.selection_test import Run, _assignment_repo, _name, _next, _wis
from agent_toolkit._atk.loop.selection_test import _notes as _notes
from agent_toolkit._atk.loop.selection_test import _run as _run
from agent_toolkit._atk.loop.surplus_test import _observe
from agent_toolkit._atk.wi import listing_candidates
from agent_toolkit._common import agents_db, usage_observation, usage_settings
from agent_toolkit._testing import limit_policies
from agent_toolkit.atk_test import _write_awi_file

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(autouse=True)
def _accounts() -> None:
    usage_settings.record_metadata("claude", {"account": "fixture", "contract": "team"})
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro"})


@pytest.mark.parametrize(
    ("percent", "elapsed", "found", "exhausted"),
    [
        (99.5, 0.9, True, False),
        (90, 0.9, False, False),
        (50, 0.9, False, False),
        (100, 0.9, True, True),
        (99.9, 0.9999, False, False),
    ],
    ids=["within_hours", "within_a_day", "left_over", "exhausted", "reset_comes_first"],
)
def test_only_a_week_that_ends_within_hours_is_found(percent: float, elapsed: float, found: bool, exhausted: bool) -> None:
    _observe("claude", "weekly_all", percent, elapsed=elapsed, contract="team")
    deadlines = quota_deadline.find()
    assert [item.exhausted for item in deadlines] == ([exhausted] if found else [])


def test_a_recent_burst_is_found_before_the_average_pace_shows_it() -> None:
    now = time.time()
    resets_at = now + 3 * 86400
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "claude", "fixture", "weekly_all", percent, resets_at, now - age, duration_seconds=7 * 86400, contract="team"
            )
            for age, percent in ((2400.0, 70.0), (10.0, 90.0))
        ]
    )
    assert quota_deadline.find(now)
    assert not quota_deadline.find(now + 3600), "古い観測で判定する"


def test_codex_ends_at_its_reserve_and_never_when_it_resets_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    _observe("codex", "codex:primary", 85, elapsed=0.3, contract="pro")
    assert not quota_deadline.find()
    limit_policies.use(monkeypatch, "codex", reserve_percent=50)
    assert quota_deadline.find()
    _observe("codex", "codex:primary", 100, elapsed=0.3, contract="pro")
    monkeypatch.setattr(quota_deadline.config_resolution, "codex_auto_reset_enabled", lambda: True)
    assert quota_deadline.find()
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro", "reset_available_count": 1})
    assert not quota_deadline.find()


def test_an_agy_worker_is_stopped_only_by_the_quota_of_its_model_group() -> None:
    _observe("agy", "gemini-weekly", 99.5, elapsed=0.9, group="gemini-neon,gemini-helium")
    _observe("agy", "3p-weekly", 10, elapsed=0.9, group="claude-opus-5-5")
    deadlines = quota_deadline.find()

    def deadline(engine: str, model: str) -> quota_deadline.Deadline | None:
        return quota_deadline.Worker("worker", engine, model, True).deadline(deadlines)

    gemini = deadline("agy", "gemini-4-neon")
    assert gemini is not None and "agy（gemini系統）の週の枠が" in gemini.text
    assert deadline("agy", "claude-opus-5-5") is None
    assert deadline("claude", "claude-opus-5-5") is None


@pytest.fixture(name="lane")
def _lane(
    tmp_path: pathlib.Path,
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    _assignment_repo(tmp_path, notes, monkeypatch)
    _write_awi_file(notes, _name(1))
    with pytest.raises(SystemExit) as result:
        atk.main(_next(run("candidates")), home=tmp_path)
    assert result.value.code == 0, capsys.readouterr().err
    capsys.readouterr()
    worker = {"engine": "claude", "connection": "subscription", "status": "running"}
    monkeypatch.setattr(lane_records, "delegate_agents", lambda _wis: ["worker"])
    monkeypatch.setattr(agents_db, "read", lambda _agent: worker)
    monkeypatch.setattr(selection, "_quota_block", lambda: (False, ""))
    return worker


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize(
    ("percent", "worker", "closed"),
    [
        (99.5, {}, True),
        (99.5, {"status": "completed"}, True),
        (99.5, {"engine": "codex"}, False),
        (99.5, {"connection": "payg"}, False),
        (50, {}, False),
    ],
    ids=["ending", "ending_and_stopped", "other_engine", "payg", "left_over"],
)
def test_the_table_does_not_add_wis_to_a_lane_whose_quota_ends_within_hours(
    percent: float,
    worker: dict[str, str],
    closed: bool,
    limit: int,
    lane: dict[str, Any],
    notes: pathlib.Path,
    run: Run,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(listing_candidates.RepositorySnapshot, "lane_limit", limit)
    lane.update(worker)
    _observe("claude", "weekly_all", percent, elapsed=0.9, contract="team")
    _write_awi_file(notes, added := _name(2))

    table = run("candidates")
    reason = "lane-01は担当のClaudeの週の枠が"
    if not closed:
        assert _wis(_next(table)) == [_name(1), added] and reason not in table
        return
    assert reason in table and "途中で止まるためWIを足さない" in table
    if limit == 1:
        assert "## 次の割り当て: なし" in table and "atk lane create " not in table
    else:
        assert _wis(_next(table)) == [added], "別のレーンで始められるWIまで待たせる"


@pytest.mark.usefixtures("notes")
def test_only_a_running_unsubmitted_lane_on_the_ending_quota_is_told(
    lane: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lane_records, "lane_wi_ownership", lambda _record, _callers: ("owned", [_name(1)]))
    [entry] = lane_records.list_resources()["records"]
    [supervisor] = entry["record"][lane_records.ASSIGNED_BY]
    assert not quota_deadline.unsubmitted(supervisor), "枠の見込みがない"
    _observe("claude", "weekly_all", 99.5, elapsed=0.9, contract="team")
    [found] = quota_deadline.unsubmitted(supervisor)
    assert (found["title"], found["agent"], found["engine"]) == ("lane-01", "worker", "claude")
    assert "ごろに尽きる見込み" in found["text"]
    assert not quota_deadline.unsubmitted("another"), "ほかの場所のレーンを知らせる"
    with lane_records.lane_locked(pathlib.Path(entry["record_path"]), operation=lane_records.SUBMITTING):
        assert not quota_deadline.unsubmitted(supervisor), "渡している途中のレーンを知らせる"
    for change in ({"status": "completed"}, {"engine": "codex"}, {"connection": "payg"}):
        monkeypatch.setattr(agents_db, "read", lambda _agent, row=lane | change: row)
        assert not quota_deadline.unsubmitted(supervisor), change

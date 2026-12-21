"""process-loopの外の会話の分を合計から外し、2か所以上の場所の費用と利用枠を足す集計。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest
from wi_stage_costs import main
from wi_stage_costs_lane_run_test import PERIOD, _at, _claude, _homes, _record, _step
from wi_stage_costs_period import PLACE_KIND, cost_table
from wi_stage_costs_test import _register, _run

__all__ = ["_homes"]

INTERACTIVE = "40000000-0000-4000-8000-000000000001"
OUTSIDE_LANE = "40000000-0000-4000-8000-000000000002"
OUTSIDE_REVIEW = "40000000-0000-4000-8000-000000000003"
OUTSIDE_SHELL = "40000000-0000-4000-8000-000000000004"
OUTSIDE_WORK = "40000000-0000-4000-8000-000000000005"
OUTSIDE_RECORD = "/state/lanes/y/lane-09.json"


def _paths(homes: dict[str, pathlib.Path]) -> list[str]:
    return ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]


def _interactive(homes: dict[str, pathlib.Path]) -> None:
    """process-loopの外の対話が、`exec`のレーンと`lane-run`を起動した記録を足す。  pyfltr: allow-comment"""
    state, claude = homes["state"], homes["claude"]
    _claude(claude, INTERACTIVE, (_at(2), 2))
    _register(state, OUTSIDE_LANE, engine="claude", task_role="exec.subagent.md", launcher_session_id=INTERACTIVE)
    _claude(claude, OUTSIDE_LANE, (_at(3), 3))
    _register(state, OUTSIDE_REVIEW, engine="claude", task_role="exec-review.subagent.md", launcher_session_id=OUTSIDE_LANE)
    _claude(claude, OUTSIDE_REVIEW, (_at(3, 30), 1))
    command = f"atk run-script lane-run -- --record {OUTSIDE_RECORD} --model sonnet"
    _register(state, OUTSIDE_SHELL, engine="claude", launch_kind="shell", prompt=command, launcher_session_id=INTERACTIVE)
    _claude(claude, OUTSIDE_SHELL, (_at(4), 1))
    _claude(claude, OUTSIDE_WORK, (_at(4, 10), 4))
    _record(state, "outside", "20261206-000000-020.md", None, [_step("work", OUTSIDE_WORK, _at(4, 10), _at(4, 50), None)])
    path = state / "lane-runs" / "outside" / "record.json"
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"record": OUTSIDE_RECORD}), encoding="utf-8")


def test_conversations_outside_the_process_loop_are_shown_apart(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """対話から始めた`exec`・`lane-run`とその配下を、オーケストレーターと合計に入れず、別の行に示す。  pyfltr: allow-comment"""
    before = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    _interactive(homes)
    after = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    unit = before["known_usd_by_role"]["lane-run-review"]
    assert after["known_usd"] == pytest.approx(before["known_usd"])
    assert after["known_usd_by_role"] == pytest.approx(before["known_usd_by_role"])
    assert after["outside_usd"] == pytest.approx(unit * (2 + 3 + 1 + 1 + 4))
    assert after["outside_sessions"] == sorted([INTERACTIVE, OUTSIDE_LANE, OUTSIDE_REVIEW, OUTSIDE_SHELL, OUTSIDE_WORK])
    assert before["outside_usd"] == 0.0
    assert main(["period", *_paths(homes), "--wi-dir", str(homes["notes"]), *PERIOD, "--table"]) == 0
    table = capsys.readouterr().out
    assert f"process-loopの外の会話が起動した分（合計に含めない）: {unit * 11:.2f}ドル（会話5件）" in table


def _place(host: str, usd: dict[str, float], accounts: dict[str, dict[str, float]], adopted: list[str]) -> dict[str, Any]:
    return {
        "kind": PLACE_KIND,
        "host": host,
        "since": "2026-12-20T05:40:00+00:00",
        "until": "2026-12-21T03:00:00+00:00",
        "known_usd": sum(usd.values()),
        "outside_usd": 0.0,
        "usd_by_quota": usd,
        "weekly_quota_percent_by_account": accounts,
        "adopted_wis": adopted,
    }


_API: dict[str, Any] = {
    "known_usd": 80.0,
    "known_usd_by_role": {"オーケストレーター": 80.0},
    "known_usd_by_use": {},
    "adopted": 2,
    "adopted_wis": ["a.md", "b.md"],
    "unassigned_adoptions": [],
    "missing_sessions": [],
    "pruned": False,
    "orchestrator_wakes": {},
    "by_model": {"claude-opus-5-5": {"known_usd": 60.0}, "gpt-6.3-astra": {"known_usd": 20.0}},
    "methods": {
        "by_method": {},
        "regular_usd_per_adopted": None,
        "overhead_usd_per_adopted": None,
        "weekly_forecast_usd": None,
    },
}
_SINCE = datetime.datetime(2026, 12, 20, 5, 40, tzinfo=datetime.UTC)
_UNTIL = datetime.datetime(2026, 12, 21, 3, tzinfo=datetime.UTC)


def _places() -> list[dict[str, Any]]:
    here = _place(
        "euryale", {"claude": 60.0, "codex": 20.0}, {"claude": {"acct-a": 20.0}, "codex": {"acct-x": 10.0}}, ["a.md", "b.md"]
    )
    there = _place(
        "circe", {"claude": 40.0, "codex": 30.0}, {"claude": {"acct-a": 20.0}, "codex": {"acct-y": 15.0}}, ["b.md", "c.md"]
    )
    return [here, there]


def test_the_table_adds_every_place_and_counts_a_shared_account_once() -> None:
    """同じアカウントの消費は1つ分、別のアカウントの利用枠は足し、全体の採用で割る。  pyfltr: allow-comment"""
    lines = cost_table(_API, {"claude": 20.0, "codex": 10.0}, _SINCE, _UNTIL, places=_places(), excluded={}).splitlines()
    assert "合計（API換算、2か所）: 150.00ドル、採用: 3件" in lines
    assert "| euryale | 80.00 | 0.00 |" in lines and "| circe | 70.00 | 0.00 |" in lines
    # claudeは同じアカウントで、100ドルで20%を使ったので枠は500ドル。900件で割ると1件0.56ドル、  pyfltr: allow-comment
    # 実績は100ドル÷3件。  pyfltr: allow-comment
    assert "| claude | 20.0% | 100.00 | 0.56 | 33.33 | 60.0倍 |" in lines
    # codexは別のアカウントで、20ドルで10%と30ドルで15%。枠は200ドルと200ドルで、1件0.44ドル。  pyfltr: allow-comment
    assert "| codex | 25.0% | 50.00 | 0.44 | 16.67 | 37.5倍 |" in lines
    assert "| 合計 |  | 150.00 | 1.00 | 50.00 | 50.0倍 |" in lines
    assert "以下の表は、この場所（euryale）の分である。" in lines


def test_a_place_that_cannot_be_received_leaves_the_rate_unknown() -> None:
    places = _places()[:1]
    lines = cost_table(_API, {}, _SINCE, _UNTIL, places=places, excluded={"circe": "接続できない"}).splitlines()
    assert "| circe | 受け取れない（接続できない） | 不明 |" in lines
    assert "| claude | 20.0% | 60.00 | 0.33 | 不明 | 不明 |" in lines
    assert any(line.startswith("合計（API換算、1か所）: 80.00ドル") and "採用1件あたりと倍率は不明" in line for line in lines)


def test_the_summary_of_another_place_is_combined_by_the_command(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    common = ["period", *_paths(homes), "--wi-dir", str(homes["notes"]), *PERIOD]
    assert main([*common, "--summary", "--host", "circe"]) == 0
    summary = capsys.readouterr().out.strip()
    assert json.loads(summary)["kind"] == PLACE_KIND
    assert main([*common, "--table", "--host", "euryale", "--remote", summary]) == 0
    table = capsys.readouterr().out
    assert "合計（API換算、2か所）" in table and "| euryale |" in table and "| circe |" in table
    other = json.dumps(json.loads(summary) | {"since": "2026-12-05T00:00:00+00:00"})
    assert main([*common, "--table", "--host", "euryale", "--remote", other]) == 0
    assert "| circe | 受け取れない（集計期間が異なる） | 不明 |" in capsys.readouterr().out
    assert main([*common, "--remote", summary]) == 2

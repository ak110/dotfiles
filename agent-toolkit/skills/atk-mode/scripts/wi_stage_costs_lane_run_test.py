"""`lane-run`と、進め方ごとの費用の集計。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from agent_toolkit._testing.session_evidence_support import write_jsonl
from wi_stage_costs import main
from wi_stage_costs_test import (
    LANE,
    ORCHESTRATOR,
    OTHER_LANE,
    REVIEW,
    SUPERVISOR,
    WI_1,
    WI_2,
    _finalized,
    _register,
    _rollout,
    _run,
    _started,
    _usage,
    _wi,
)

WORK, CHECK, SHELL = (f"30000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
WI_RUN = "20261206-000000-003.md"
WI_BLOCKED = "20261206-000000-004.md"
PERIOD = ("--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z")


def _at(hour: int, minute: int = 0) -> str:
    return f"2026-12-06T{hour:02}:{minute:02}:00Z"


def _claude(claude: pathlib.Path, session_id: str, *responses: tuple[str, int]) -> None:
    """応答ごとに、入力だけで`tokens`百万トークンを使った会話を書く。  pyfltr: allow-comment"""
    write_jsonl(
        claude / "projects" / "p" / f"{session_id}.jsonl",
        [
            {
                "type": "assistant",
                "timestamp": at,
                "message": {
                    "id": f"{session_id}-{at}",
                    "model": "claude-sonnet-5",
                    "usage": {"input_tokens": tokens * 1_000_000, "output_tokens": 0},
                },
            }
            for at, tokens in responses
        ],
    )


def _step(name: str, session_id: str | None, start: str, end: str, cost: float | None) -> dict[str, Any]:
    return {
        "step": name,
        "role": f"lane-run-{name}",
        "model": None if session_id is None else "sonnet",
        "session_id": session_id,
        "started_at": start,
        "ended_at": end,
        "cost_usd": cost,
        "output": None,
        "head": None,
        "status": "done",
    }


def _record(state: pathlib.Path, name: str, wi: str, phase: str | None, steps: list[dict[str, Any]]) -> None:
    path = state / "lane-runs" / name / "record.json"
    path.parent.mkdir(parents=True)
    value = {
        "version": 1,
        "record": "/state/lanes/x/lane-03.json",
        "lane": "lane-03",
        "repo": "/r",
        "worktree": "/w",
        "wi": wi,
        "model": "sonnet",
        "started_at": _at(1),
        "quota_overrides": [],
        "steps": steps,
        "outcome": phase and {"phase": phase, "report": "/report.json"},
    }
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture(name="homes")
def _homes(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    homes = {name: tmp_path / name for name in ("state", "codex", "claude", "notes")}
    state, codex, claude, notes = homes.values()
    supervisor = state / "process-loop" / "supervisor"
    supervisor.mkdir(parents=True)
    orchestrators = [{"generation": 1, "session_id": ORCHESTRATOR, "reason": "起動"}]
    (supervisor / "state.json").write_text(json.dumps({"supervisor_id": SUPERVISOR, "orchestrators": orchestrators}))
    (state / "process-loop" / "state.json").write_text("{}")

    _register(state, ORCHESTRATOR, engine="claude", launcher_session_id=SUPERVISOR)
    _claude(claude, ORCHESTRATOR, (_at(1), 4))
    exec_role: dict[str, Any] = {"task_role": "exec.subagent.md", "launcher_session_id": ORCHESTRATOR}
    _register(state, LANE, **exec_role)
    _register(state, OTHER_LANE, **exec_role)
    model = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": _at(1)}
    for lane, wi in ((LANE, WI_1), (OTHER_LANE, WI_2)):
        used = _usage(_at(2), 1_000_000, 1_000_001)
        _rollout(codex, lane, [_started(_at(1)), model, used, _finalized(_at(3), f"lane-{wi}", [wi])])
    # マージ用のレーンの配下の担当も、マージ用の取り込みの費用に入る。  pyfltr: allow-comment
    _register(state, REVIEW, engine="claude", task_role="exec-review.subagent.md", launcher_session_id=OTHER_LANE)
    _claude(claude, REVIEW, (_at(2), 3))
    command = "POSIX shellでの起動部分: atk run-script lane-run -- --record /state/lanes/x/lane-03.json --model sonnet"
    _register(state, SHELL, engine="claude", launch_kind="shell", prompt=command, launcher_session_id=ORCHESTRATOR)
    _claude(claude, SHELL, (_at(4), 1))

    # 実装と直しは同じ会話で、直しは期間の内、実装の前半は期間の前にある。  pyfltr: allow-comment
    _claude(claude, WORK, ("2026-12-05T23:00:00Z", 50), (_at(4), 5), (_at(6), 2))
    _claude(claude, CHECK, (_at(5), 1))
    steps = [
        _step("work", WORK, "2026-12-05T22:00:00Z", _at(4, 30), 165.0),
        _step("review", CHECK, _at(5), _at(5, 30), 3.0),
        _step("fix", WORK, _at(5, 40), _at(6, 30), 6.0),
        _step("integrate", None, _at(7), _at(7, 10), None),
    ]
    _record(state, "a", WI_RUN, "integrated", steps)

    for name in (WI_1, WI_2, WI_RUN):
        _wi(notes, name, "adopted", _at(8))
    merge = notes / "2026" / "12" / WI_2
    merge.write_text(merge.read_text(encoding="utf-8").replace("state:", "merge_branch: feat/x\nstate:", 1), encoding="utf-8")
    return homes


def test_period_attributes_lane_run_conversations_and_splits_methods(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    roles, methods = api["known_usd_by_role"], api["methods"]["by_method"]
    unit = roles["lane-run-review"]
    assert unit > 0
    assert {name: usd / unit for name, usd in roles.items() if name != "exec"} == pytest.approx(
        {
            "lane-run-work": 5,
            "lane-run-review": 1,
            "lane-run-fix": 2,
            "lane-run": 1,
            "exec-review": 3,
            "オーケストレーター": 4,
        }
    )
    assert {name: row["adopted"] for name, row in methods.items()} == {"exec": 1, "lane-run": 1, "merge": 1, "other": 3}
    lane = roles["exec"] / 2
    assert {name: row["known_usd"] for name, row in methods.items()} == pytest.approx(
        {"exec": lane, "lane-run": unit * 9, "merge": lane + unit * 3, "other": unit * 4}
    )
    assert sum(row["known_usd"] for row in methods.values()) == pytest.approx(sum(roles.values()))
    regular = (lane + unit * 9) / 2
    assert api["methods"]["regular_usd_per_adopted"] == pytest.approx(regular)
    assert api["methods"]["weekly_forecast_usd"] == pytest.approx((regular + unit * 4 / 3) * 900)
    # 登録に無い会話の採用も割り当て済みとし、採用1件あたりの費用を不明にしない。  pyfltr: allow-comment
    assert api["adopted"] == 3 and api["usd_per_adopted"] is not None
    (run,) = api["lane_runs"]
    assert run["wis"] == [WI_RUN] and run["known_usd"] == pytest.approx(unit * 8)
    assert run["recorded_usd"] == pytest.approx(9.0)


def test_period_table_shows_methods_whose_total_matches_roles(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    assert main(["period", *paths, "--wi-dir", str(homes["notes"]), *PERIOD, "--table"]) == 0
    sections = capsys.readouterr().out.split("\n\n")

    def total(heading: str, column: int) -> float:
        (section,) = [text for text in sections if text.startswith(f"| {heading} |")]
        return sum(float(line.split(" | ")[column]) for line in section.splitlines()[2:])

    assert total("進め方", 2) == pytest.approx(total("役割", 1), abs=0.05)
    assert total("進め方", 2) > 0
    assert any(text.startswith("普通の項目の額") and "週900件の総額の見込み: " in text for text in sections)


def test_blocked_run_costs_stay_in_lane_run_and_adoption_goes_to_exec(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _wi(homes["notes"], WI_BLOCKED, "adopted", _at(9))
    session = "30000000-0000-4000-8000-000000000009"
    _claude(homes["claude"], session, (_at(8), 6))
    _record(homes["state"], "b", WI_BLOCKED, "blocked", [_step("work", session, _at(8), _at(9), None)])
    broken = homes["state"] / "lane-runs" / "c" / "record.json"
    broken.parent.mkdir()
    broken.write_text("{}", encoding="utf-8")
    result = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)
    api = result["api_cost"]
    methods, unit = api["methods"]["by_method"], api["known_usd_by_role"]["lane-run-review"]
    assert methods["lane-run"]["adopted"] == 1 and methods["exec"]["adopted"] == 2
    assert methods["lane-run"]["known_usd"] == pytest.approx(unit * 15)
    assert [run["recorded_usd"] for run in api["lane_runs"] if run["wis"] == [WI_BLOCKED]] == [None]
    assert any(str(broken) in warning for warning in result["warnings"])


def test_merge_run_is_counted_as_merge(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]) -> None:
    """マージ用の取り込みは、複数件の採用も、コマンドを動かした担当の費用も`merge`に入る。  pyfltr: allow-comment"""
    wis = [f"20261206-000000-01{n}.md" for n in (1, 2, 3)]
    for name in wis:
        _wi(homes["notes"], name, "adopted", _at(9))
        path = homes["notes"] / "2026" / "12" / name
        path.write_text(path.read_text(encoding="utf-8").replace("state:", "merge_branch: feat/x\nstate:", 1), encoding="utf-8")
    shell, record = "30000000-0000-4000-8000-000000000010", "/state/lanes/x/lane-merge.json"
    before = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]["methods"]["by_method"]
    command = f"atk run-script lane-run -- --record {record}"
    _register(homes["state"], shell, engine="claude", launch_kind="shell", prompt=command, launcher_session_id=ORCHESTRATOR)
    _claude(homes["claude"], shell, (_at(8), 2))
    _record(homes["state"], "merge", WI_RUN, "integrated", [_step("merge", None, _at(8), _at(8, 1), None)])
    path = homes["state"] / "lane-runs" / "merge" / "record.json"
    merge = {"included": [{"wi": wi} for wi in wis[:2]], "excluded": [{"wi": wis[2], "reason": "ユーザーコメントがある"}]}
    value = json.loads(path.read_text(encoding="utf-8")) | {"wi": None, "model": None, "merge": merge, "record": record}
    path.write_text(json.dumps(value), encoding="utf-8")
    result = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)
    api = result["api_cost"]
    after, unit = api["methods"]["by_method"], api["known_usd_by_role"]["lane-run-review"]
    assert not [warning for warning in result["warnings"] if "lane-run" in warning]
    assert after["merge"]["adopted"] == 4 and after["lane-run"] == before["lane-run"]
    assert after["merge"]["known_usd"] == pytest.approx(before["merge"]["known_usd"] + unit * 2)

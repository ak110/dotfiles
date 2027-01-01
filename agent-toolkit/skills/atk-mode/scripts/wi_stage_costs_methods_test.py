from __future__ import annotations

import json
import pathlib
import typing
from typing import Any

import pytest
from agent_toolkit._atk.lane_result import LaneResult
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
    _output,
    _register,
    _rollout,
    _run,
    _started,
    _usage,
    _wi,
)

PERIOD = ("--since", "2026-12-06T00:00:00Z", "--until", "2026-12-07T00:00:00Z")


def _at(hour: int, minute: int = 0) -> str:
    return f"2026-12-06T{hour:02}:{minute:02}:00Z"


def _claude(claude: pathlib.Path, session_id: str, *responses: tuple[str, int]) -> None:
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
    _register(state, REVIEW, engine="claude", task_role="exec-review.subagent.md", launcher_session_id=OTHER_LANE)
    _claude(claude, REVIEW, (_at(2), 3))
    for name in (WI_1, WI_2):
        _wi(notes, name, "adopted", _at(8))
    merge = notes / "2026" / "12" / WI_2
    merge.write_text(merge.read_text(encoding="utf-8").replace("state:", "merge_branch: feat/x\nstate:", 1), encoding="utf-8")
    return homes


def test_period_splits_costs_and_adoptions_by_method(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    api = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    roles, methods = api["known_usd_by_role"], api["methods"]["by_method"]
    unit = roles["exec-review"] / 3
    assert unit > 0
    assert roles["オーケストレーター"] == pytest.approx(unit * 4)
    assert {name: row["adopted"] for name, row in methods.items()} == {"exec": 1, "merge": 1, "other": 2}
    lane = roles["exec"] / 2
    assert {name: row["known_usd"] for name, row in methods.items()} == pytest.approx(
        {"exec": lane, "merge": lane + unit * 3, "other": unit * 4}
    )
    assert methods["exec"]["usd_per_adopted"] == pytest.approx(lane)
    assert sum(row["known_usd"] for row in methods.values()) == pytest.approx(sum(roles.values()))
    assert api["methods"]["weekly_forecast_usd"] == pytest.approx(sum(roles.values()) / 2 * 900)
    assert api["adopted"] == 2 and api["usd_per_adopted"] is not None


def test_nested_lane_costs_follow_the_outer_lane_in_both_breakdowns(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _register(homes["state"], OTHER_LANE, task_role="exec.subagent.md", launcher_session_id=LANE)
    outer = homes["notes"] / "2026" / "12" / WI_1
    text = outer.read_text(encoding="utf-8")
    outer.write_text(text.replace("state:", "source: surplus-improvement\nstate:", 1), encoding="utf-8")
    api = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    roles = api["known_usd_by_role"]
    methods = api["methods"]["by_method"]
    assert methods["exec"]["known_usd"] == pytest.approx(roles["exec"] + roles["exec-review"])
    assert methods["merge"]["known_usd"] == 0
    assert methods["other"]["known_usd"] == roles["オーケストレーター"]
    assert {(role, kind) for role, _, kind, *_ in api["usd_by_role_model_kind"]} == {
        ("exec", "surplus"),
        ("exec-review", "surplus"),
        ("オーケストレーター", "shared"),
    }


def test_agents_started_without_a_role_document_are_named(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    state, claude = homes["state"], homes["claude"]
    launched: dict[str, Any] = {"engine": "claude", "launcher_session_id": ORCHESTRATOR}
    names = [f"30000000-0000-4000-8000-00000000000{number}" for number in range(5)]
    for sid, kind, label, count in zip(
        names,
        ("delegate", "delegate", "explore", "delegate", "delegate"),
        ("survey-ci", "survey-logs", "lookup", "post-release-check", ""),
        (100, 200, 1, 50, 1),
        strict=True,
    ):
        _register(state, sid, launch_kind=kind, label=label, **launched)
        _claude(claude, sid, (_at(2), count))
    api = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)["api_cost"]
    roles = api["known_usd_by_role"]
    unit = roles["exec-review"] / 3
    assert {name: usd / unit for name, usd in roles.items() if ": " in name} == pytest.approx(
        {"delegate: survey…": 300, "explore: その他": 1, "delegate: post-release-check": 50, "delegate: その他": 1}
    )
    assert "不明" not in roles
    assert sum(roles.values()) == pytest.approx(api["known_usd"])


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
    assert any(text.startswith("週900件の総額の見込み: ") for text in sections)


def _submitted(at: str, phase: str, lane: str, branch: str | None, *treatments: str) -> dict[str, Any]:
    return _output(
        at,
        {
            "lane_id": lane,
            "phase": phase,
            "head": "a" * 40,
            "branch": branch,
            "treatments": list(treatments),
            "report": f"/r/{lane}-{at}-{phase}.json",
        },
    )


def _hand_over(homes: dict[str, pathlib.Path], *events: dict[str, Any], branch: str) -> None:
    used = _usage(_at(2), 1_000_000, 1_000_001)
    model = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": _at(1)}
    _rollout(homes["codex"], OTHER_LANE, [_started(_at(1)), model, used, *events])
    path = homes["notes"] / "2026" / "12" / WI_2
    path.write_text(path.read_text(encoding="utf-8").replace("feat/x", branch), encoding="utf-8")


@pytest.mark.parametrize("entered", ["handoff/new", "handoff/other"])
def test_handed_lane_is_counted_once_after_its_branch_enters(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], entered: str
) -> None:
    label = f"{WI_2}: 採用（`WI:`の行を持つコミット1件、状態 processing）"
    returned = _submitted(_at(3), "submitted", "lane-b", "handoff/old", label)
    again = _submitted(_at(4), "submitted", "lane-b", "handoff/new", label)
    elsewhere = "20261206-000000-009.md"
    _wi(homes["notes"], elsewhere, "adopted", _at(8))
    mention = _output(_at(3), {"触れただけのWI": elsewhere})
    _hand_over(homes, returned, mention, again, branch=entered)
    report = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)
    counted = entered == "handoff/new"
    lanes = {lane["lane_sessions"][0]: lane for lane in report["lanes"]}
    assert set(lanes) == ({LANE, OTHER_LANE} if counted else {LANE})
    assert report["api_cost"]["adopted"] == (2 if counted else 1)
    methods = report["api_cost"]["methods"]["by_method"]
    assert (methods["exec"]["adopted"], methods["merge"]["adopted"]) == ((3, 0) if counted else (2, 1))
    assert report["api_cost"]["unassigned_adoptions"] == sorted([elsewhere] if counted else [elsewhere, WI_2])
    if counted:
        lane = lanes[OTHER_LANE]
        assert (lane["wis"], lane["wi_count"], len(lane["integrations"])) == ([WI_2], 1, 1)
        assert lane["total_tokens"] > 0
        assert sum(mode["lanes"] for mode in report["modes"].values()) == 2


def test_table_reads_handed_lanes_from_history(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]) -> None:
    label = f"{WI_2}: 採用（`WI:`の行を持つコミット1件、状態 processing）"
    _hand_over(homes, _submitted(_at(3), "submitted", "lane-b", "handoff/new", label), branch="handoff/new")
    path = homes["notes"] / "2026" / "12" / WI_2
    path.write_text(path.read_text(encoding="utf-8").replace(_at(8), "2026-12-07T08:00:00Z"), encoding="utf-8")
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    following = ("--since", "2026-12-07T00:00:00Z", "--until", "2026-12-08T00:00:00Z")
    assert main(["period", *paths, "--wi-dir", str(homes["notes"]), *following, "--table"]) == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("| execの担当 |"))
    assert row.split(" | ")[1] == "1"


@pytest.mark.parametrize("phase", typing.get_args(LaneResult.model_fields["phase"].annotation))
def test_every_lane_result_can_complete_a_lane(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    _hand_over(homes, _submitted(_at(3), phase, "lane-b", "handoff/new", f"{WI_2}: 採用"), branch="handoff/new")
    report = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)
    assert OTHER_LANE in {session for lane in report["lanes"] for session in lane["lane_sessions"]}


def test_unknown_adoption_of_handed_lanes_is_warned(homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]) -> None:
    _hand_over(homes, _submitted(_at(3), "submitted", "lane-b", "handoff/new", f"{WI_2}: 採用"), branch="handoff/new")
    report = _run(homes, capsys, "period", *PERIOD)
    assert any("渡したレーンを取り込みの集計から外した" in warning for warning in report["warnings"])


def test_handoff_adopted_before_the_period_still_separates_lanes(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = "20261201-000000-001.md"
    _wi(homes["notes"], earlier, "adopted", "2026-12-01T08:00:00Z")
    path = homes["notes"] / "2026" / "12" / earlier
    path.write_text(
        path.read_text(encoding="utf-8").replace("state:", "merge_branch: handoff/old\nstate:", 1), encoding="utf-8"
    )
    first = "30000000-0000-4000-8000-000000000001"
    prompt = "所有登録: /state/lanes/x/lane-b.json\n"
    role: dict[str, Any] = {"task_role": "exec.subagent.md", "launcher_session_id": ORCHESTRATOR, "prompt": prompt}
    _register(homes["state"], first, created_at="2026-12-01T00:00:00+00:00", **role)
    _register(homes["state"], OTHER_LANE, created_at="2026-12-06T00:00:00+00:00", **role)
    old = "2026-12-01T01:00:00Z"
    events = [
        _started(old),
        _usage(old, 1_000, 1_001),
        _submitted(old, "submitted", "lane-b", "handoff/old", f"{earlier}: 採用"),
    ]
    _rollout(homes["codex"], first, events)
    _hand_over(homes, _submitted(_at(3), "submitted", "lane-b", "handoff/new", f"{WI_2}: 採用"), branch="handoff/new")
    report = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)
    assert [OTHER_LANE] in [lane["lane_sessions"] for lane in report["lanes"]]


_CUT_LANE = "lane-20261206-000000-002"
_CUT_OUTPUT = (
    f'20261206-000000-002.md: 採用（`WI:`の行を持つコミット1件、状態 processing）"], "report": "/r/{_CUT_LANE}.json"}}'
)


@pytest.mark.parametrize("record", ["branch", "note"])
def test_lane_with_cut_output_gets_its_wis_from_the_record_in_the_wi(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], record: str
) -> None:
    prompt = f"所有登録: /state/lanes/x/{_CUT_LANE}.json\n"
    _register(homes["state"], OTHER_LANE, task_role="exec.subagent.md", launcher_session_id=ORCHESTRATOR, prompt=prompt)
    cut = {"output": _CUT_OUTPUT}
    _hand_over(homes, _output(_at(3), cut), branch=f"handoff/{_CUT_LANE}-{'a' * 40}")
    folder = homes["notes"] / "2026" / "12"
    if record == "note":
        text = (folder / WI_2).read_text(encoding="utf-8")
        text = "".join(line for line in text.splitlines(keepends=True) if not line.startswith("merge_branch:"))
        (folder / WI_2).write_text(f"{text}- メモ: 取り込んだ\n  レーン: {_CUT_LANE}\n", encoding="utf-8")
    elsewhere, unnamed = "20261206-000000-008.md", "20261206-000000-009.md"
    for name in (elsewhere, unnamed):
        _wi(homes["notes"], name, "adopted", _at(8))
    text = (folder / elsewhere).read_text(encoding="utf-8")
    branch = f"merge_branch: handoff/lane-20261206-000000-008-{'b' * 40}\nstate:"
    (folder / elsewhere).write_text(text.replace("state:", branch, 1), encoding="utf-8")

    report = _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)

    assert {lane["lane_sessions"][0]: lane["wis"] for lane in report["lanes"]} == {LANE: [WI_1], OTHER_LANE: [WI_2]}
    assert report["api_cost"]["unassigned_adoptions"] == [elsewhere, unnamed]
    reasons = {wi["name"]: wi["reason"] for wi in report["processed_wis_unassigned"]}
    assert "別の場所" in reasons[elsewhere] and "レーンの記録がない" in reasons[unnamed]
    assert report["api_cost"]["unassigned_adoption_reasons"] == dict.fromkeys(reasons.values(), 1)
    assert report["api_cost"]["methods"]["by_method"]["merge"]["adopted"] == 1


@pytest.mark.parametrize("source", ["list", "prompt"])
def test_mention_of_another_lanes_wi_keeps_costs_and_counts(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str], source: str
) -> None:
    elsewhere = "20261206-000000-008.md"
    _wi(homes["notes"], elsewhere, "adopted", _at(2, 59))
    path = homes["notes"] / "2026" / "12" / elsewhere
    branch = f"merge_branch: handoff/lane-20261206-000000-008-{'b' * 40}\nstate:"
    path.write_text(path.read_text(encoding="utf-8").replace("state:", branch, 1), encoding="utf-8")

    def report(mention: str) -> dict[str, Any]:
        prompt = "所有登録: /state/lanes/x/lane-20261206-000000-001.json\n"
        if source == "prompt":
            prompt += mention
        _register(homes["state"], LANE, task_role="exec.subagent.md", launcher_session_id=ORCHESTRATOR, prompt=prompt)
        model = {"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}, "timestamp": _at(1)}
        used = _usage(_at(2), 1_000_000, 1_000_001)
        listing = _output(_at(2, 30), {"list": mention if source == "list" else ""})
        done = _finalized(_at(3), "lane-20261206-000000-001", [WI_1])
        _rollout(homes["codex"], LANE, [_started(_at(1)), model, used, listing, done])
        return _run(homes, capsys, "period", "--wi-dir", str(homes["notes"]), *PERIOD)

    before, after = report(""), report(elsewhere)
    assert after["processed_wis_unassigned"] == before["processed_wis_unassigned"]
    assert "別の場所" in after["processed_wis_unassigned"][0]["reason"]
    assert [lane["wis"] for lane in after["lanes"]] == [lane["wis"] for lane in before["lanes"]]
    assert after["api_cost"]["methods"] == before["api_cost"]["methods"]

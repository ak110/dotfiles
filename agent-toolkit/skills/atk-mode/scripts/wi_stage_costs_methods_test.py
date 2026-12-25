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

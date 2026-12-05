"""判断の入出力の契約（形の検証、誤りの示し方、実行の照合）を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import time
import typing

import pytest

from agent_toolkit._atk.loop import judgments, model
from agent_toolkit._common import skill_modes
from agent_toolkit._testing import loop_support


def _write(kind: str, judgment_id: str = "j-1", **fields: typing.Any) -> str:
    base = {"judgment_id": judgment_id, "kind": kind, "created_at": time.time()}
    state = loop_support.summary().model_dump()
    defaults: dict[str, dict[str, typing.Any]] = {
        "select": {"queue": [], "lanes": [], "free": 1, "qcd": {}},
        "accept": loop_support.accept_input(judgment_id).model_dump(exclude={"judgment_id", "kind", "created_at"}),
        "comment": {
            "request": loop_support.request().model_dump(),
            "report": None,
            "state": state,
            "allowed_actions": ["pause_lane", "submit_wi"],
        },
        "escalate": {"problem": {"kind": "stalled", "lane_id": "lane-01", "detail": "停滞", "attempts": 2}, "state": state},
    }
    judgments.write_input(model.JUDGMENT_INPUT.validate_python({**base, **defaults[kind], **fields}))
    return judgment_id


def test_judgment_kinds_match_run_skill_modes() -> None:
    assert typing.get_args(model.JudgmentKind) == skill_modes.PROCESS_LOOP_JUDGMENTS


@pytest.mark.parametrize(
    ("kind", "result"),
    [
        ("select", {"allocations": [{"repo": "r", "wis": ["a.md"], "reason": "急ぎ"}], "summary": "1件"}),
        ("accept", {"verdict": "revise", "message": "試験を足す", "reasons": ["試験が無い"]}),
        ("comment", {"response": "止めた。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}),
        ("escalate", {"action": "ask_user", "question": "認証を更新するか", "reason": "権限の欠け"}),
    ],
)
def test_valid_result_is_saved_and_read_back_for_the_same_run(kind, result) -> None:
    judgment_id = _write(kind)
    path = judgments.submit(judgment_id, json.dumps(result), run_id="run-a")
    assert path == judgments.result_path(judgment_id)
    assert judgments.read_result(judgment_id, run_id="run-a").model_dump(exclude_defaults=True) == result
    with pytest.raises(judgments.DecisionError, match="別の実行"):
        judgments.read_result(judgment_id, run_id="run-b")


def test_only_the_confirmed_record_of_the_same_launch_is_collected() -> None:
    judgment_id = _write("escalate")
    result = {"action": "ask_user", "question": "認証を更新するか", "reason": "権限の欠け"}
    judgments.submit(judgment_id, json.dumps(result), run_id="run-a")
    with pytest.raises(judgments.DecisionError, match="完了記録が無い"):
        judgments.read_confirmed(judgment_id, launch="L1")
    with pytest.raises(judgments.DecisionError, match="別の実行"):
        judgments.confirm(judgment_id, run_id="run-b", launch="L1")

    judgments.confirm(judgment_id, run_id="run-a", launch="L1")
    judgments.submit(judgment_id, json.dumps({**result, "question": "後から書いた問い"}), run_id=None)

    assert judgments.read_confirmed(judgment_id, launch="L1").model_dump(exclude_defaults=True) == result
    with pytest.raises(judgments.DecisionError, match="この起動のものではない"):
        judgments.read_confirmed(judgment_id, launch="L2")


@pytest.mark.parametrize(
    ("kind", "result", "problem"),
    [
        ("accept", {"verdict": "revise", "reasons": ["x"]}, "messageが必須"),
        ("accept", {"verdict": "escalate", "reasons": ["x"]}, "questionは"),
        ("accept", {"verdict": "ok", "reasons": ["x"]}, "verdict:"),
        ("accept", {"verdict": "accept", "reasons": []}, "reasons:"),
        ("accept", {"verdict": "accept", "reasons": ["x"], "extra": 1}, "extra:"),
        ("select", {"allocations": [{"repo": "r", "wis": ["a"], "reason": "x"}] * 2, "summary": "s"}, "free（1件）以下"),
        ("comment", {"response": "中断した。", "actions": [{"kind": "abort"}]}, "allowed_actionsに無い操作: abort"),
        ("escalate", {"action": "ask_user", "reason": "x"}, "questionは"),
    ],
)
def test_wrong_shape_is_rejected_with_location_and_not_saved(kind, result, problem) -> None:
    judgment_id = _write(kind)
    with pytest.raises(judgments.DecisionError) as raised:
        judgments.submit(judgment_id, json.dumps(result), run_id="run-a")
    assert any(problem in line for line in raised.value.problems), raised.value.problems
    assert not judgments.result_path(judgment_id).exists()


def test_unreadable_json_and_missing_input_are_reported() -> None:
    judgment_id = _write("accept")
    with pytest.raises(judgments.DecisionError, match="JSONとして読めない"):
        judgments.submit(judgment_id, "{verdict: accept}", run_id=None)
    with pytest.raises(judgments.DecisionError, match="入力が無い"):
        judgments.submit("absent", "{}", run_id=None)
    with pytest.raises(judgments.DecisionError, match="識別子の形"):
        judgments.result_path("../escape")


def test_input_is_written_once() -> None:
    _write("accept")
    with pytest.raises(FileExistsError):
        _write("accept")


@pytest.mark.parametrize(("cap", "accepted"), [(1, True), (None, True), (True, False), ("1", False), (1.0, False)])
def test_capacity_cap_accepts_only_integer_or_null(cap, accepted) -> None:
    judgment_id = _write("comment", allowed_actions=["set_capacity_cap"])
    text = json.dumps({"response": "上限を変えた。", "actions": [{"kind": "set_capacity_cap", "max": cap}]})
    if accepted:
        judgments.submit(judgment_id, text, run_id="run-1")
        saved = judgments.read_result(judgment_id, run_id="run-1")
        assert isinstance(saved, model.CommentResult) and saved.actions[0] == model.SetCapacityCap(
            kind="set_capacity_cap", max=cap
        )
    else:
        with pytest.raises(judgments.DecisionError, match="actions.0.set_capacity_cap.max"):
            judgments.submit(judgment_id, text, run_id=None)
        assert not judgments.result_path(judgment_id).exists()

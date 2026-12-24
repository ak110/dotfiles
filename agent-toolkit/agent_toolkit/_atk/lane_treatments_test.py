"""統合でのWIの扱いを決める規則が、誤りやすい入力で推測の採用をしないことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_treatments
from agent_toolkit._atk.lane_treatments import Facts, Row
from agent_toolkit._atk.wi import partial_record
from agent_toolkit._testing.wi_entry_files import with_observation

_WI = "20261223-000000-001.md"
_OID = "a" * 40
_PLAIN = "# 件名\n"
_PARTIAL = _PLAIN + "\n" + partial_record.body(_OID)
_OBSERVED = with_observation(_PLAIN, commit=_OID)
_OBSERVED_THEN_PARTIAL = _OBSERVED + "\n" + partial_record.body(_OID)
_PARTIAL_THEN_OBSERVED = with_observation(_PARTIAL, commit=_OID)


@pytest.mark.parametrize(
    ("facts", "expected", "stops"),
    [
        pytest.param(Facts(text=_PLAIN, commits=1), "adopt", False, id="commitあり"),
        pytest.param(Facts(text=_PLAIN), "untouched", False, id="commitなし"),
        pytest.param(Facts(text=_OBSERVED, commits=1), "observe", False, id="観測だけが残る"),
        pytest.param(Facts(text=_OBSERVED), "observe", False, id="前の統合で入れた観測待ち"),
        pytest.param(Facts(text=_PARTIAL, commits=1), None, True, id="途中成果の後の新しいcommit"),
        pytest.param(Facts(text=_PARTIAL), "untouched", False, id="途中成果の2回目の統合で変更なし"),
        pytest.param(Facts(text=_OBSERVED_THEN_PARTIAL, commits=1), None, True, id="観測の後に途中成果"),
        pytest.param(Facts(text=_PARTIAL_THEN_OBSERVED, commits=1), "observe", False, id="途中成果の後に観測"),
        pytest.param(Facts("adopted", _PLAIN, 1), "done", False, id="採用で終了済み"),
        pytest.param(Facts("rejected", _PLAIN), "done", False, id="不採用で終了済み"),
        pytest.param(Facts("adopted", _OBSERVED_THEN_PARTIAL, 2), "done", False, id="終了が記録に優先"),
        pytest.param(Facts("inbox", _PLAIN, 1), "untouched", False, id="戻したWIは採用しない"),
        pytest.param(Facts("hold", _PLAIN, 1), "untouched", False, id="保留のWIは採用しない"),
        pytest.param(Facts(None, "", 1), None, True, id="原本なしのcommit"),
        pytest.param(Facts(None), "untouched", False, id="原本もcommitもない"),
        pytest.param(Facts(text=_PLAIN, landed=True), None, True, id="ほかのレーンが統合したcommitだけがある"),
        pytest.param(Facts(text=_PARTIAL, landed=True), "untouched", False, id="統合済みの途中成果に今回は手を付けていない"),
        pytest.param(Facts(text=_PLAIN, commits=1, unlanded=True), None, True, id="Gitを変えない統合で未統合"),
    ],
)
def test_treatment_without_choice(facts: Facts, expected: str | None, stops: bool) -> None:
    decision = lane_treatments.decide([_WI], {}, {_WI: facts})
    [row] = decision.rows
    assert bool(decision.problems) is stops and decision.unlabeled is None
    assert row["treatment"] != "adopt" if stops else row["treatment"] == expected


@pytest.mark.parametrize(
    ("treatment", "facts", "expected", "message"),
    [
        ("adopt", Facts(), "adopt", None),
        ("adopt", Facts(text=_PARTIAL, commits=1), "adopt", None),
        ("adopt", Facts("adopted"), "done", None),
        ("reject", Facts("adopted"), "done", "既にadoptedで終わっている"),
        ("adopt", Facts("rejected"), "done", "既にrejectedで終わっている"),
        ("continue", Facts("adopted"), "done", "既にadoptedで終わっている"),
        ("adopt", Facts(None), "adopt", "WIのファイルが見つからない"),
        ("continue", Facts(commits=1), "continue", None),
        ("return", Facts(commits=1), "return", None),
        ("return", Facts("inbox"), "return", "処理中でない"),
        ("untouched", Facts(), "untouched", None),
        ("untouched", Facts(landed=True), "untouched", None),
        ("done", Facts(), "untouched", None),
        ("untouched", Facts(text=_OBSERVED, commits=1), "observe", None),
        ("untouched", Facts(commits=1), "untouched", "扱わないWIのcommitが統合の範囲にある"),
        ("untouched", Facts("adopted", commits=1), "done", None),
    ],
)
def test_choice_is_checked_against_facts(treatment: Any, facts: Facts, expected: str, message: str | None) -> None:
    row: Row = {"name": _WI, "treatment": treatment, "chosen": True}
    decision = lane_treatments.decide([_WI], {_WI: row}, {_WI: facts})
    assert decision.rows[0]["treatment"] == expected
    assert [message in problem for problem in decision.problems if message] == ([True] if message else [])
    assert message or not decision.problems


@pytest.mark.parametrize(
    ("facts", "row", "suspected"),
    [
        (Facts(), None, True),
        (Facts(), {"treatment": "adopt"}, True),
        (Facts(), {"treatment": "continue"}, True),
        (Facts(), {"treatment": "return"}, True),
        (Facts(), {"treatment": "adopt", "commit": _OID}, False),
        (Facts(), {"treatment": "reject"}, False),
        (Facts(), {"treatment": "untouched"}, False),
        (Facts(commits=1), None, False),
        (Facts("adopted"), None, False),
        (Facts(text=_OBSERVED), None, False),
    ],
)
def test_missing_trailer_is_suspected_only_with_an_unlabeled_commit(
    facts: Facts, row: dict[str, Any] | None, suspected: bool
) -> None:
    chosen: Any = {} if row is None else {_WI: {"name": _WI, "chosen": True, **row}}
    assert lane_treatments.decide([_WI], chosen, {_WI: facts}).unlabeled is None
    decision = lane_treatments.decide([_WI], chosen, {_WI: facts}, [_OID])
    assert (decision.unlabeled is not None) is suspected
    if decision.unlabeled is not None:
        assert _WI in decision.unlabeled and _OID[:12] in decision.unlabeled and "--leave" in decision.unlabeled


def test_choice_for_unassigned_wi_is_rejected() -> None:
    row: Row = {"name": "other.md", "treatment": "adopt", "chosen": True}
    assert "割当に無いWI" in lane_treatments.decide([_WI], {"other.md": row}, {_WI: Facts()}).problems[0]


def _args(**options: list[str]) -> argparse.Namespace:
    return argparse.Namespace(**options)


def test_options_are_read_into_rows(tmp_path: pathlib.Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("長い根拠\n2行目\n", encoding="utf-8")
    rows = lane_treatments.requested(
        _args(
            adopt=[f"a.md={_OID}", "b"],
            reject=["c.md=効果が=ない"],
            return_wi=["d.md=up1, up2.md", "e.md"],
            continue_wi=["f.md"],
            leave=["g.md"],
            note=["a.md=短い根拠"],
            note_file=[f"b.md={note}"],
        )
    )
    assert rows["a.md"] == {"name": "a.md", "treatment": "adopt", "chosen": True, "commit": _OID, "note": "短い根拠"}
    assert rows["b.md"].get("note") == "長い根拠\n2行目"
    assert rows["c.md"].get("note") == "効果が=ない"
    assert rows["d.md"].get("upstream") == ["up1.md", "up2.md"] and "upstream" not in rows["e.md"]
    assert (rows["f.md"]["treatment"], rows["g.md"]["treatment"]) == ("continue", "untouched")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"adopt": ["a.md"], "reject": ["a.md=理由"]}, "扱いを2回指定"),
        ({"reject": ["a.md"]}, "不採用には理由が要る"),
        ({"reject": ["a.md=理由"], "note": ["a.md=別"]}, "メモを2回指定"),
        ({"continue_wi": ["a.md"], "note": ["a.md=根拠"]}, "指定したWIにだけ"),
        ({"note": ["a.md=根拠"]}, "指定したWIにだけ"),
        ({"continue_wi": ["a.md=理由"]}, "ファイル名だけを受け取る"),
        ({"note_file": ["a.md=/nonexistent/note.md"]}, "メモのファイルを読めない"),
        ({"adopt": ["a.md"], "note": ["a.md={{integrated_head_short}}で反映"]}, "置き換わっていない参照"),
    ],
)
def test_contradicting_options_are_rejected(options: dict[str, list[str]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        lane_treatments.requested(_args(**options))

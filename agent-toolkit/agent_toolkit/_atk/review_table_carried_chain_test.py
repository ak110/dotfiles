"""「前回から残存」の指摘が続いた管理表で、修正を依頼する前に方式見直しの欠けが分かることを検証する。

合成した表は、別プロジェクトの文書中心のレーンの管理表（2026-12-09、4ラウンド）の区分と連鎖を写したもの。
元の表は取得できないため、行番号・区分・元の指摘の連鎖（行19→24→32、行23→26→33、行21→25、行28→34）だけを再現する。
pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table as table
from agent_toolkit._review import review_table_format
from agent_toolkit._testing import review_bodies
from agent_toolkit._testing.review_table_support import _TRACK, _isolated_home, repair_decision

__all__ = ["_isolated_home"]

_ROUND_ONE_ROWS = 14
_CARRIED_ORIGIN_BY_ROUND: dict[int, dict[int, int]] = {
    2: {15: 1, 16: 2, 17: 3, 18: 4},
    3: {24: 19, 25: 21, 26: 23},
    4: {32: 24, 33: 26, 34: 28},
}
_OTHER_CLASSIFICATION_BY_ROUND: dict[int, dict[int, str]] = {
    2: {19: "前回の見落とし", 20: "修正に起因", 21: "前回の見落とし", 22: "新しい変更", 23: "修正に起因"},
    3: {27: "前回の見落とし", 28: "修正に起因", 29: "新しい変更", 30: "前回の見落とし", 31: "修正に起因"},
    4: {},
}


def _answer(path: pathlib.Path, row_id: int, *, carried: bool) -> None:
    if carried:
        review_bodies.similar_review_record(path, row_id)
        body = review_bodies.response_body("全ての出現を直した", acceptance="合成条件で確認", similar=1, axes="記述の全出現")
    else:
        body = review_bodies.response_body("直した")
    table.respond(path, "", "", "", "", body, "", row_id=row_id)


def _start_round(path: pathlib.Path, round_value: int) -> None:
    carried_sources = set(_CARRIED_ORIGIN_BY_ROUND[round_value].values())
    for row_id in range(1, len(table.read_rows(path)) + 1):
        if row_id in carried_sources:
            continue
        table.recheck(path, row_id, str(round_value), "完了")
    for target, source in _CARRIED_ORIGIN_BY_ROUND[round_value].items():
        table.recheck(path, source, str(round_value), "未対応", review_bodies.issue_body(f"行{source}と同じ主張の別の出現"))
        assert len(table.read_rows(path)) == target
    for target, classification in _OTHER_CLASSIFICATION_BY_ROUND[round_value].items():
        table.add(
            path,
            str(round_value),
            _TRACK,
            f"docs/ops.md:{target}",
            review_bodies.issue_body(f"指摘{target}", classification),
            "仕様",
        )
        assert len(table.read_rows(path)) == target


def _validate_for_repair(tmp_path: pathlib.Path, path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    capsys.readouterr()
    with pytest.raises(SystemExit) as returned:
        atk.main(["review-table", "validate", str(path), "--for-repair"], home=tmp_path)
    assert isinstance(returned.value.code, int)
    return returned.value.code, capsys.readouterr().err


@pytest.mark.parametrize("round_value", [2, 3, 4])
def test_carried_rows_need_method_review_before_repair(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], round_value: int
) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    for row_id in range(1, _ROUND_ONE_ROWS + 1):
        table.add(path, "1", _TRACK, f"docs/ops.md:{row_id}", review_bodies.issue_body(f"指摘{row_id}"), "仕様")
        table.record_decision(path, row_id, repair_decision())
        _answer(path, row_id, carried=False)
    for previous in range(2, round_value):
        _start_round(path, previous)
        for row_id, source in _CARRIED_ORIGIN_BY_ROUND[previous].items():
            table.record_decision(path, row_id, repair_decision(preceding_row=source))
            _answer(path, row_id, carried=True)
        for row_id in _OTHER_CLASSIFICATION_BY_ROUND[previous]:
            table.record_decision(path, row_id, repair_decision())
            _answer(path, row_id, carried=False)

    _start_round(path, round_value)
    code, error = _validate_for_repair(tmp_path, path, capsys)
    assert code == 1
    assert "修正前の採否を確認できない" in error
    for row_id, source in _CARRIED_ORIGIN_BY_ROUND[round_value].items():
        before = path.read_bytes()
        with pytest.raises(ValueError) as rejected:
            table.record_decision(path, row_id, repair_decision())
        message = str(rejected.value)
        assert f"前回から残存の元の指摘: 行{source}" in message
        assert all(f"{label} 欠落" in message for label in review_table_format.METHOD_REVIEW_LABELS)
        assert path.read_bytes() == before
        table.record_decision(path, row_id, repair_decision(preceding_row=source))
    for row_id in _OTHER_CLASSIFICATION_BY_ROUND[round_value]:
        table.record_decision(path, row_id, repair_decision())
    assert _validate_for_repair(tmp_path, path, capsys) == (0, "")

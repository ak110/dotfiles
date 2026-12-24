from __future__ import annotations

from pathlib import Path

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table, review_table_cli
from agent_toolkit._review import review_table_format, table_inputs
from agent_toolkit._testing import review_bodies
from agent_toolkit._testing.review_table_support import _parser, repair_decision


def test_optional_repair_decision_tracks_disposition_when_recorded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "4", "exec-review", "契約反映", "先頭のキーによって新しい依頼が反映されない", "仕様")
    review_table.add(path, "5", "exec-review", "配送確定", "逆順で確定した訂正が不明欄に残る", "仕様")
    reason_file = tmp_path / "decision.txt"
    adoption = "採否: 採用\n理由: 現行契約の欠落を補う"
    reason_file.write_text(adoption, encoding="utf-8")
    parser = _parser()
    save = parser.parse_args(["review-table", "respond", str(path), "--row-id=2", f"--decision-file={reason_file}"])
    repair = parser.parse_args(["review-table", "validate", str(path), "--for-repair"])
    assert review_table_cli.dispatch(save) == 0
    assert review_table_cli.dispatch(repair) == 0
    assert review_table.summary(path, 5)["unanswered_count"] == 1
    rows = review_table.read_rows(path)
    assert review_table_format.issue_content(rows[1]) == "逆順で確定した訂正が不明欄に残る"
    capsys.readouterr()
    assert review_table.show(path, row_id=2, field="decision") == 0
    assert capsys.readouterr().out == adoption

    with pytest.raises(ValueError, match="記録した採否"):
        review_table.respond(path, "", "", "", "", "", "対象外とする", 2)


@pytest.mark.parametrize("body", ["実害がない", "採否:", "採否: 採用\n採否: 移管"])
def test_undecidable_decision_leaves_table_unchanged(tmp_path: Path, body: str) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "追加要求の指摘")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="採否") as failed:
        review_table.record_decision(path, 1, body)
    assert "--decision" in getattr(failed.value, "next_action", "")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("body", "value"),
    [
        ("採否: 不採用\n理由: 採用する実益がない", "不採用"),
        ("採否: 不採用（要求外）", "不採用"),
        ("- **採否**: 移管する（採用しない）", "移管"),
        ("採用\n欠落を補う", "採用"),
    ],
)
def test_decision_is_read_from_free_text(body: str, value: str) -> None:
    assert review_table_format.parse_decision(body) == value


def test_decision_option_takes_the_value_and_a_free_reason(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "追加要求の指摘")
    reason = tmp_path / "reason.txt"
    reason.write_text("20261104-183257-001.mdで扱う", encoding="utf-8")
    base = ["review-table", "respond", str(path), "--row-id=1"]
    assert review_table_cli.dispatch(_parser().parse_args([*base, "--decision=移管", f"--decision-file={reason}"])) == 0
    assert review_table_cli.dispatch(_parser().parse_args([*base, f"--no-response-reason-file={reason}"])) == 0
    (row,) = review_table.read_rows(path)
    assert review_table_format.decision_content(row) == "採否: 移管\n20261104-183257-001.mdで扱う"
    assert review_table_format.response_state(row) == "transferred"


def test_respond_records_transfer_without_ceremony(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "追加要求の指摘", "要件")
    body = "別AWIへ移管する\n移管先: 20261104-183257-001.md"
    reason = tmp_path / "reason.txt"
    reason.write_text(body, encoding="utf-8")
    review_table.record_decision(path, 1, "採否: 移管")
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "respond", str(path), "--row-id=1", f"--no-response-reason-file={reason}"], home=tmp_path)
    assert result.value.code == 0
    rows = review_table.read_rows(path)
    assert review_table_format.response_content(rows[0][6]) == body
    assert review_table_format.response_state(rows[0]) == "transferred"


def test_first_response_records_the_decision_together(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    for name in ("採用する指摘", "採らない指摘", "採否のない指摘"):
        review_table.add(path, "1", "exec-review", "file.py", name)
    adoption = repair_decision()
    rejection = "採否: 不採用\n理由: 要求外"
    assert review_table.respond(path, "", "", "", "", "直した", "", 1, corrected_decision=adoption) == 0
    assert review_table.respond(path, "", "", "", "", "", "要求外", 2, corrected_decision=rejection) == 0
    rows = review_table.read_rows(path)
    assert [review_table_format.decision_content(row) for row in rows] == [adoption, rejection, ""]
    assert [review_table_format.response_state(row) for row in rows[:2]] == ["adopted", "rejected"]
    before = path.read_bytes()
    with pytest.raises(ValueError, match="一致しない"):
        review_table.respond(path, "", "", "", "", "直した", "", 3, corrected_decision=rejection)
    assert path.read_bytes() == before


def test_corrects_decision_with_response_only_before_recheck(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "挙動が違う")
    adoption = repair_decision()
    reason = "現在の条件では既存動作"
    rejection = "採否: 不採用"
    repaired = "直した"
    review_table.add(path, "1", "exec-review", "other.py", "別の指摘")
    review_table.record_decision(path, 1, adoption)
    review_table.record_decision(path, 2, adoption)
    review_table.respond(path, "", "", "", "", repaired, "", 1)
    review_table.respond(path, "", "", "", "", repaired, "", 2)
    assert review_table.recheck(path, 2, "2", "完了") == 0
    with pytest.raises(ValueError, match="記録した採否"):
        review_table.respond(path, "", "", "", "", "", reason, 1)
    assert review_table.respond(path, "", "", "", "", "", reason, 1, corrected_decision=rejection) == 0
    assert review_table_format.decision_content(review_table.read_rows(path)[0]) == rejection
    assert review_table.recheck(path, 1, "2", "完了") == 0
    frozen = path.read_bytes()
    with pytest.raises(ValueError, match="有効な判定"):
        review_table.respond(path, "", "", "", "", repaired, "", 1, corrected_decision=adoption)
    assert review_table.respond(path, "", "", "", "", "", reason, 1, corrected_decision=rejection) == 0
    assert path.read_bytes() == frozen


def test_withdrawn_carried_finding_validates_cleanly(tmp_path: Path) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "module.py:10", "指摘A", "仕様")
    review_table.respond(path, "", "", "", "", review_bodies.response_body("直した"), "", 1)
    review_table.recheck(path, 1, "2", "未対応", "残る問題")
    review_table.recheck(path, 1, "2", "完了")
    table_inputs.require_repair_decisions(path)
    assert review_table.validate(path) == 0

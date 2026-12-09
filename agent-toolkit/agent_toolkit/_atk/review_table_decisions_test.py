from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table, review_table_cli
from agent_toolkit._common import next_action
from agent_toolkit._review import review_table_format, table_inputs
from agent_toolkit._testing import review_bodies
from agent_toolkit._testing.review_table_support import _parser, repair_decision


def test_repair_decision_is_separate_from_response(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "4", "exec-review", "契約反映", "先頭のキーによって新しい依頼が反映されない", "仕様")
    review_table.add(path, "5", "exec-review", "配送確定", "逆順で確定した訂正が不明欄に残る", "仕様")
    reason_file = tmp_path / "decision.txt"
    original = path.read_bytes()
    adoption = (
        "採否: 採用\n判定対象: 元の要件・完成条件の未達\n"
        "発生条件と頻度: 合成した逆順で再現、通常利用は未計測\n最大の影響: 担当が確定済みの訂正を再送する\n"
        "処置量: 現在の契約を置き換える条件分岐を一つ減らす\n比較の根拠: 逆順の例外を増やすより配送履歴を分離する\n"
        "同一論点の前回行: 行1\n維持: 逆順の例外を増やす\n縮小: 配送確定と現行指示の更新を分ける\n"
        "置換: 更新イベントを保存する\n保つ要求: 配送済みの訂正と現在の指示を区別する\n方式の結論: 縮小"
    )
    parser = _parser()
    save = parser.parse_args(["review-table", "respond", str(path), "--row-id=2", f"--decision-file={reason_file}"])
    repair = parser.parse_args(["review-table", "validate", str(path), "--for-repair"])
    with pytest.raises(ValueError, match="修正前の採否を確認できない"):
        review_table_cli.dispatch(repair)
    for label in ("採否", "発生条件と頻度", "最大の影響", "処置量", "置換"):
        reason_file.write_text(
            "\n".join(line for line in adoption.splitlines() if not line.startswith(f"{label}:")), encoding="utf-8"
        )
        with pytest.raises(ValueError, match=label):
            review_table_cli.dispatch(save)
        assert path.read_bytes() == original

    defects = (
        adoption.replace("採否: 採用\n", "")
        .replace("処置量: 現在の契約を置き換える条件分岐を一つ減らす", "処置量:")
        .replace("同一論点の前回行: 行1", "同一論点の前回行: 行1\n同一論点の前回行: なし")
    )
    reason_file.write_text(defects, encoding="utf-8")
    with pytest.raises(ValueError) as rejected:
        review_table_cli.dispatch(save)
    assert all(label in str(rejected.value) for label in ("採否:", "処置量:", "同一論点の前回行:"))
    assert path.read_bytes() == original

    reason_file.write_text(adoption, encoding="utf-8")
    assert review_table_cli.dispatch(save) == 0
    with pytest.raises(ValueError, match="ラウンド4・row-id 1"):
        review_table_cli.dispatch(repair)
    review_table.record_decision(path, 1, repair_decision())
    assert review_table_cli.dispatch(repair) == 0
    assert review_table.summary(path, 5)["unanswered_count"] == 1
    rows = review_table.read_rows(path)
    assert review_table_format.issue_content(rows[1]) == "逆順で確定した訂正が不明欄に残る"
    capsys.readouterr()
    assert review_table.show(path, row_id=2, field="decision") == 0
    assert capsys.readouterr().out == adoption
    assert rows[1][5:] == ["", ""]

    with pytest.raises(ValueError, match="記録した採否"):
        review_table.respond(path, "", "", "", "", "", "根拠の所在: 対象外\n判断主体: メイン", 2)
    assert path.read_bytes() != original
    assert review_table.read_rows(path) == rows


@pytest.mark.parametrize("disposition", ("不採用", "移管"))
def test_repair_cannot_close_an_acknowledged_gap_without_fixing_it(tmp_path: Path, disposition: str) -> None:
    path = tmp_path / "current.exec-review.tsv"
    finding = "元の必須結果が出ない\n類似見直し完了件数: 1\n検収: 公開操作から必須結果まで到達する"
    review_table.add(path, "1", "exec-review", "機能出力", finding)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="元の未達は不採用・移管にできない"):
        review_table.record_decision(path, 1, repair_decision(disposition))
    with pytest.raises(ValueError, match="修正前の採否"):
        table_inputs.require_repair_decisions(path)
    assert path.read_bytes() == before and review_table.summary(path, 1)["unanswered_count"] == 1

    review_table.record_decision(path, 1, repair_decision())
    table_inputs.require_repair_decisions(path)
    assert review_table.summary(path, 1)["unanswered_count"] == 1


def test_repair_adopts_unrelated_finding_and_transfers_added_requirement(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "2", "exec-review", "旧案件", "別件の確認", "仕様")
    review_table.record_decision(path, 1, repair_decision("不採用", scope="通常利用での実害"))
    review_table.respond(path, "", "", "", "", "", "根拠の所在: 対象外\n判断主体: メイン", 1)
    old = path.read_bytes()
    review_table.add(path, "4", "exec-review", "入力確認", "別の原因で読めない", "仕様")
    adoption = (
        "採否: 採用\n判定対象: 元の要件・完成条件の未達\n"
        "発生条件と頻度: 初回に1回\n最大の影響: 読めない\n処置量: 入力の検証1か所\n"
        "比較の根拠: 成功時の挙動は変えない\n同一論点の前回行: なし"
    )
    with pytest.raises(ValueError, match="直前ラウンド"):
        review_table.record_decision(path, 2, adoption.replace("前回行: なし", "前回行: 行1"))
    review_table.record_decision(path, 2, adoption)
    review_table.add(path, "4", "exec-review", "追加仕様", "追加の新画面\n区分: 要求追加", "要件")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="要求追加は元の修正に採用できない"):
        review_table.record_decision(path, 3, adoption)
    assert path.read_bytes() == before
    transfer = adoption.replace("採否: 採用", "採否: 移管").replace("元の要件・完成条件の未達", "追加要求")
    review_table.record_decision(path, 3, transfer)
    table_inputs.require_repair_decisions(path)
    review_table.respond(path, "", "", "", "", "", "根拠の所在: 別の要求\n判断主体: メイン\n移管先: 20261104-183257-001.md", 3)
    assert review_table_format.response_state(review_table.read_rows(path)[2]) == "transferred"
    assert path.read_bytes().startswith(old)


def test_error_introduced_by_change_is_adopted_by_its_harm_not_reviewer_label(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "docs/guide.md", "手順の数値が実装と一致しない（追加改善）", "仕様")
    adoption = (
        "採否: 採用\n判定対象: 追加改善\n"
        "発生条件と頻度: 手順を読むたび\n最大の影響: 読者が誤った値を設定する\n処置量: 1行\n"
        "比較の根拠: 変更が持ち込んだ誤り\n同一論点の前回行: なし"
    )
    before = path.read_bytes()
    with pytest.raises(ValueError, match="追加改善は元の修正に採用できない") as rejected:
        review_table.record_decision(path, 1, adoption)
    assert "判定対象を要求の目的と実害から決め直す" in str(getattr(rejected.value, "next_action", rejected.value))
    assert path.read_bytes() == before
    review_table.record_decision(path, 1, adoption.replace("判定対象: 追加改善", "判定対象: 通常利用での実害"))
    table_inputs.require_repair_decisions(path)


@pytest.mark.parametrize("maker", ("メイン", "レーン担当", "統括", "ユーザー", "レビュー担当"))
def test_respond_records_decision_and_transfer(tmp_path: Path, maker: str) -> None:
    path = tmp_path / "current.exec-review.tsv"
    legacy = ["1", "exec-review", "file.py", "旧指摘", "詳細", "", "根拠の所在: メインの技術判断"]
    pending = ["1", "exec-review", "file.py", "新指摘", "仕様", "", ""]
    path.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in (legacy, pending)),
        encoding="utf-8",
    )
    body = f"根拠の所在: 次回の要求として登録した\n判断主体: {maker}\n移管先: 20261104-183257-001.md"
    reason = tmp_path / "reason.txt"
    reason.write_text(body, encoding="utf-8")
    review_table.record_decision(path, 2, repair_decision("移管", scope="追加要求"))
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "respond", str(path), "--row-id=2", f"--no-response-reason-file={reason}"], home=tmp_path)
    assert result.value.code == 0
    rows = review_table.read_rows(path)
    assert len(rows) == 2 and rows[0] == legacy
    assert review_table_format.issue_content(rows[1]) == pending[3]
    assert rows[1][:3] == pending[:3] and rows[1][4:6] == pending[4:6]
    assert review_table_format.response_content(rows[1][6]) == body
    assert review_table_format.response_state(rows[1]) == "transferred"


@pytest.mark.parametrize(
    "metadata",
    (
        "",
        "判断主体:",
        "前置き 判断主体: メイン",
        "判断主体: その他",
        "判断主体: メインが判断",
        "判断主体: メイン\n判断主体: ユーザー",
        "判断主体: メイン\n移管先:",
        "判断主体: メイン\n移管先: ../20261104-183257-001.md",
        "判断主体: メイン\n移管先: 20261104-183257-001.md 補足",
        "判断主体: メイン\n移管先: 20261104-183257-001.md\n移管先: 20261104-183257-002.md",
    ),
)
def test_respond_rejects_invalid_decision_metadata(tmp_path: Path, metadata: str) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "指摘")
    before = path.read_bytes()
    reason = tmp_path / "reason.txt"
    reason.write_text(f"根拠の所在: 計画の範囲\n{metadata}", encoding="utf-8")
    with pytest.raises(SystemExit) as result:
        atk.main(["review-table", "respond", str(path), "--row-id=1", f"--no-response-reason-file={reason}"], home=tmp_path)
    assert result.value.code != 0
    assert path.read_bytes() == before


@pytest.mark.parametrize("marked", (False, True))
@pytest.mark.parametrize("disposition", ("採用", "不採用", "移管"))
def test_final_response_requires_prior_decision(tmp_path: Path, marked: bool, disposition: str) -> None:
    path = tmp_path / "current.exec-review.tsv"
    issue = review_bodies.issue_body("挙動が違う") if marked else "旧形式の未応答指摘"
    if marked:
        review_table.add(path, "1", "exec-review", "file.py", review_table_format.mark_issue(issue, "exec-review", "file.py"))
    else:
        review_table.add(path, "1", "exec-review", "file.py", issue)
    response = review_bodies.response_body("直した", acceptance="実行して確認") if disposition == "採用" else ""
    reason = "" if response else review_bodies.reason_body("観測した条件")
    if disposition == "移管":
        reason += "\n移管先: 20261104-183257-001.md"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="採否"):
        review_table.respond(path, "", "", "", "", response, reason, 1)
    assert path.read_bytes() == before
    assert review_table.summary(path, 1)["unanswered_count"] == 1

    review_table.record_decision(path, 1, repair_decision(disposition, scope="通常利用での実害"))
    assert review_table.respond(path, "", "", "", "", response, reason, 1) == 0
    assert review_table.summary(path, 1)["answered_count"] == 1


def test_corrects_decision_with_response_only_before_recheck(tmp_path: Path) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "挙動が違う")
    adoption = repair_decision()
    reason = review_bodies.reason_body("現在の条件では既存動作")
    rejection = repair_decision("不採用", scope="通常利用での実害")
    repaired = review_bodies.response_body("直した")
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


@pytest.mark.parametrize("option", ("", "--response-file", "--no-response-reason-file"))
def test_incomplete_decision_guides_retry_for_the_same_operation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "挙動が違う")
    response = tmp_path / "response.txt"
    if option:
        review_table.record_decision(path, 1, repair_decision())
        review_table.respond(path, "", "", "", "", review_bodies.response_body("修正した"), "", 1)
    disposition = "不採用" if option == "--no-response-reason-file" else "採用"
    body = review_bodies.reason_body("実害なし") if disposition == "不採用" else review_bodies.response_body("直した")
    response.write_text(body, encoding="utf-8")
    decision = tmp_path / "decision.txt"
    complete = repair_decision(disposition, scope="通常利用での実害")
    decision.write_text("\n".join(line for line in complete.splitlines() if not line.startswith("処置量:")), encoding="utf-8")
    argv = ["review-table", "respond", str(path), "--row-id", "1", "--decision-file", str(decision)]
    if option:
        argv.extend((option, str(response)))
    before = path.read_bytes()
    capsys.readouterr()
    with pytest.raises(SystemExit) as failed:
        atk.main(argv, home=tmp_path)
    assert failed.value.code == 1
    diagnostic = capsys.readouterr().err
    assert "処置量:" in diagnostic
    suffix = f" {option} <{'応答本文' if option == '--response-file' else '対応不要理由本文'}>" if option else ""
    assert f"--decision-file <採否本文>{suffix}`で補う" in diagnostic
    assert path.read_bytes() == before

    decision.write_text(complete, encoding="utf-8")
    with pytest.raises(SystemExit) as recovered:
        atk.main(argv, home=tmp_path)
    assert recovered.value.code == 0
    row = review_table.read_rows(path)[0]
    assert review_table_format.decision_content(row) == complete
    if option:
        assert review_table_format.response_content(row[5 if disposition == "採用" else 6]) == body
    else:
        assert row[5:] == ["", ""]


@pytest.mark.parametrize(
    ("wrong_line", "example"),
    [
        ("採否:", "採否: 採用"),
        ("判定対象: 実害あり", "判定対象: 通常利用での実害"),
    ],
)
def test_repair_decision_error_shows_usable_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], wrong_line: str, example: str
) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "入力が反映されない")
    before = path.read_bytes()
    decision = tmp_path / "decision.txt"
    label = wrong_line.split(":", 1)[0] + ":"
    complete = repair_decision(scope="通常利用での実害")
    wrong = "\n".join(wrong_line if line.startswith(label) else line for line in complete.splitlines())
    decision.write_text(wrong, encoding="utf-8")
    argv = ["review-table", "respond", str(path), "--row-id=1", "--decision-file", str(decision)]
    with pytest.raises(SystemExit, match="1"):
        atk.main(argv, home=tmp_path)
    assert path.read_bytes() == before
    (shown_example,) = [
        line.removeprefix("入力例: ") for line in capsys.readouterr().err.splitlines() if line.startswith("入力例: ")
    ]
    assert shown_example == example

    decision.write_text(wrong.replace(wrong_line, shown_example, 1), encoding="utf-8")
    with pytest.raises(SystemExit, match="0"):
        atk.main(argv, home=tmp_path)
    assert review_table_format.decision_content(review_table.read_rows(path)[0]) == complete


def test_initial_response_with_decision_guides_two_step_recording(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "current.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "file.py", "入力が反映されない")
    before = path.read_bytes()
    decision = tmp_path / "decision.txt"
    decision.write_text(repair_decision(), encoding="utf-8")
    response = tmp_path / "response.txt"
    response.write_text(review_bodies.response_body("入力を反映した"), encoding="utf-8")
    base = ["review-table", "respond", str(path), "--row-id", "1"]
    with pytest.raises(SystemExit, match="1"):
        atk.main([*base, "--decision-file", str(decision), "--response-file", str(response)], home=tmp_path)
    diagnostic = capsys.readouterr().err
    assert path.read_bytes() == before
    assert "row-id 1に訂正する採否と応答の組がない" in diagnostic
    assert "入力例: atk review-table respond <表の絶対パス> --row-id 1 --decision-file " in diagnostic

    with pytest.raises(SystemExit, match="0"):
        atk.main([*base, "--decision-file", str(decision)], home=tmp_path)
    assert review_table.summary(path, 1)["unanswered_count"] == 1
    with pytest.raises(SystemExit, match="0"):
        atk.main([*base, "--response-file", str(response)], home=tmp_path)
    assert review_table.summary(path, 1)["answered_count"] == 1


def _round_advanced_by_first_row(path: Path) -> None:
    """round 1の指摘2行のうち、1行目だけに採否・応答・round 2の再確認を記録した表を作る。  pyfltr: allow-comment

    例は2026-12-08のlane-04の表で、行ごとに採否・応答・再確認を順に実行し、1行目の再確認で現在のroundが2へ進んだ。
    """
    review_table.add(path, "1", "exec-review", "module.py:10", "指摘A", "仕様")
    review_table.add(path, "1", "exec-review", "module.py:20", "指摘B", "仕様")
    review_table.record_decision(path, 1, repair_decision())
    review_table.respond(path, "", "", "", "", review_bodies.response_body("直した"), "", 1)
    review_table.recheck(path, 1, "2", "完了")


def test_previous_round_finding_without_decision_records_decision_before_response(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    _round_advanced_by_first_row(path)
    before = path.read_bytes()

    with pytest.raises(next_action.ActionableError, match="row-id 2は採否が未記録のため、応答を記録できない") as rejected:
        review_table.respond(path, "", "", "", "", review_bodies.response_body("直した"), "", 2)
    assert "--decision-file" in rejected.value.next_action
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="修正前の採否を確認できない.*ラウンド1・row-id 2"):
        table_inputs.require_repair_decisions(path)

    capsys.readouterr()
    assert review_table.record_decision(path, 2, repair_decision()) == 0
    assert "次の応答（--response-file）に要る行頭ラベル" in capsys.readouterr().out
    table_inputs.require_repair_decisions(path)
    review_table.respond(path, "", "", "", "", review_bodies.response_body("直した"), "", 2)
    assert review_table.validate(path) == 0

    with pytest.raises(next_action.ActionableError, match="採否と応答を記録済み") as rewritten:
        review_table.record_decision(path, 2, repair_decision("不採用", scope="通常利用での実害"))
    assert "--round" not in rewritten.value.next_action


def test_previous_round_decision_is_not_rewritten_and_guides_the_response(tmp_path: Path) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    _round_advanced_by_first_row(path)
    review_table.record_decision(path, 2, repair_decision())
    before = path.read_bytes()
    with pytest.raises(next_action.ActionableError, match="ラウンド1の採否を記録済みで、同じtrackの現在のroundは2") as rejected:
        review_table.record_decision(path, 2, repair_decision("不採用", scope="通常利用での実害"))
    assert "--round" not in rejected.value.next_action
    assert "--row-id 2 --response-file" in rejected.value.next_action
    assert path.read_bytes() == before


def test_response_without_decision_fails_validation_until_matching_decision(tmp_path: Path) -> None:
    """採否の無い応答が残った表は検査で失敗し、応答に合う採否を後から記録すると通る。  pyfltr: allow-comment

    既存の表は、採否の記録を求める条件が現在のroundに依っていた間に、採否の無い応答を持ちうる。
    """
    path = tmp_path / "plan.exec-review.tsv"
    _round_advanced_by_first_row(path)
    rows = review_table.read_rows(path)
    response = review_bodies.response_body("直した")
    rows[1][5] = response
    rows[1][5] = review_table_format.response_with_history(response, "", "")
    rows[1][5] += "\n" + review_table_format.bind_recheck("再確認: ラウンド2 完了", 2, rows[1][5])
    path.write_text("".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in row) + "\n" for row in rows))
    assert review_table.summary(path, 2)["recheck_counts"]["完了"] == 2

    with pytest.raises(ValueError, match="応答があり採否が無い実行レビューの指摘がある: row-id 2"):
        review_table.validate(path)
    with pytest.raises(ValueError, match="応答があり採否が無い: row-id 2"):
        table_inputs.require_repair_decisions(path)
    assert review_table.validate(path, require_responses=False) == 0

    before = path.read_bytes()
    with pytest.raises(ValueError, match=r"採否（不採用）は記録済みの応答（採用）と一致しない"):
        review_table.record_decision(path, 2, repair_decision("不採用", scope="通常利用での実害"))
    assert path.read_bytes() == before

    review_table.record_decision(path, 2, repair_decision())
    assert review_table.validate(path) == 0
    table_inputs.require_repair_decisions(path)
    saved = review_table.read_rows(path)[1]
    assert saved[5] == rows[1][5]
    assert review_table.summary(path, 2)["recheck_counts"]["完了"] == 2


def test_withdrawn_carried_finding_is_not_a_response_without_decision(tmp_path: Path) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "module.py:10", "指摘A", "仕様")
    review_table.record_decision(path, 1, repair_decision())
    review_table.respond(path, "", "", "", "", review_bodies.response_body("直した"), "", 1)
    review_table.recheck(path, 1, "2", "未対応", review_bodies.issue_body("残る問題"))
    review_table.recheck(path, 1, "2", "完了")
    assert review_table_format.undecided_response_rows(review_table.read_rows(path)) == []
    assert review_table.validate(path) == 0


def test_decision_value_defects_are_reported_with_missing_labels(tmp_path: Path) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    review_table.add(path, "1", "exec-review", "module.py:10", "指摘A", "仕様")
    body = "採否: 採る\n判定対象: 不明\n同一論点の前回行: なし"
    with pytest.raises(ValueError) as rejected:
        review_table.record_decision(path, 1, body)
    message = str(rejected.value)
    assert "採否: 正規値でない" in message and "判定対象: 正規値でない" in message
    assert all(f"{label} 欠落" in message for label in ("発生条件と頻度:", "最大の影響:", "処置量:", "比較の根拠:"))

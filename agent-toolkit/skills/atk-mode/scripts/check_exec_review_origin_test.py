import argparse
import json
import pathlib

import pytest
from agent_toolkit._atk import run_script


def test_emit_review_template_uses_contract_order_and_does_not_pass_as_evidence(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = tmp_path / "20261201-160001-001.md"
    original.write_text(
        "## 反映内容と反映先\n\n- 公開操作を追加する。\n\n## 完成条件\n\n1. 操作の結果を返す。\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {original.name} | 1 | 補足条件 | 操作の結果を返す。 | 完成条件1 |\n"
        f"| {original.name} | 反映1 | 主要完成状態 | 公開操作を追加する。 | 反映内容1 |\n",
        encoding="utf-8",
    )

    def run(*args: str) -> int:
        return run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=list(args)))

    template = ["--emit-template", "--review-contract", str(contract), str(original)]
    assert run(*template) == 0
    rows = capsys.readouterr().out
    assert rows.splitlines() == [f"{original.name} 完成条件{number}: 未達 — 根拠: 未記入" for number in ("1", "反映1")]
    report = tmp_path / "report.md"
    head = "a" * 40
    report.write_text(f"レビューHEAD: {head}\n{rows}", encoding="utf-8")
    verify = [str(report), str(original), "--review-head", head, "--review-contract", str(contract)]
    assert run(*verify) == 1
    assert "完成条件1: 未達" in capsys.readouterr().err
    report.write_text(f"レビューHEAD: {head}\n" + rows.replace("未達 — 根拠: 未記入", "達成 — 根拠: 操作で結果を得た"))
    assert run(*verify) == 0
    capsys.readouterr()
    contract.write_text("条件表がない。\n", encoding="utf-8")
    assert run(*template) == 1
    assert "完成条件の雛形を出せない" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("case", "diagnosis"),
    [
        ("actual", ""),
        ("legacy", ""),
        ("origin-only", ""),
        ("major-missing", "完成条件反映1: 判定が無いか重複"),
        ("major-duplicate", "完成条件反映1: 判定が無いか重複"),
        ("major-failed", "完成条件反映1: 未達"),
        ("major-unsupported", "完成条件反映1: 根拠不足"),
        ("supplement-failed", "完成条件1: 未達"),
        ("supplement-unsupported", "完成条件1: 根拠不足"),
        ("supplement-unknown", "完成条件2: 条件表にない判定"),
        ("pending-adopt", "完成条件1: 根拠不足"),
        ("pending-observation", ""),
        ("evidence-missing", "返却に記した固定対象証拠のWI集合"),
        ("unmatched-head", "レビューHEADが採用に使うレビューHEADと一致しない"),
        ("missing-path", "不足 1件"),
        ("duplicate-path", "実物の対応に重複 1件"),
        ("unexpected-path", "余分 1件"),
        ("condition-missing", "完成条件1: 判定が無いか重複"),
        ("condition-duplicate", "完成条件1: 判定が無いか重複"),
        ("not-achieved", "原文要求1: 重複または未達"),
        ("outside-record", "正式な返却と同じディレクトリ"),
        ("local-fixed", ""),
        ("local-no-evidence", "完成条件1: 未達"),
        ("local-other-head", "修正後証拠の条件・HEAD"),
        ("local-other-log-head", "修正後HEADと条件の検証記録が無い"),
        ("local-other-condition", "修正後証拠の条件・HEAD"),
        ("local-other-log-condition", "修正後HEADと条件の検証記録が無い"),
        ("local-other-wi", "この採用対象の受理した完成条件が無い"),
        ("local-missing-log", "修正後HEADと条件の検証記録が無い"),
        ("local-recheck", "再レビュー不要が独立文脈レビューの返却で確定していない"),
        ("local-another-failure", "完成条件反映1: 未達"),
        ("local-wrong-scope", "不足 1件"),
    ],
)
@pytest.mark.parametrize("fixed_scope", [True, False], ids=["fixed-scope", "without-scope"])
def test_review_condition_binding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str, diagnosis: str, fixed_scope: bool
) -> None:
    if not fixed_scope and case in {
        "evidence-missing",
        "missing-path",
        "duplicate-path",
        "unexpected-path",
        "outside-record",
        "local-wrong-scope",
    }:
        pytest.skip("固定対象を照合する場合だけ対象一覧を必要とする")
    name = "20261128-232501-001.md"
    original = tmp_path / name
    phrase = "対象2件から機能を利用できる。"
    original.write_text(
        f"## 反映内容と反映先\n\n- {phrase}\n\n## 完成条件\n\n1. {phrase}\n\n## ユーザー指摘の逐語引用\n\n> {phrase}\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | 反映1 | 主要完成状態 | {phrase} | 反映内容1 |\n"
        f"| {name} | 1 | 補足条件 | {phrase} | 完成条件1 |\n"
        f"| {name} | 引用1 | 原文照合 | {phrase} | 引用1 |\n",
        encoding="utf-8",
    )
    report_dir = tmp_path / "review"
    report_dir.mkdir()
    scope = report_dir / "evidence.txt" if case != "outside-record" else tmp_path / "unrelated.txt"
    report = report_dir / "report.md"
    expected = tmp_path / "expected.txt"
    targets = "features/a.md\nfeatures/b.md\n"
    expected.write_text(targets, encoding="utf-8")
    scope.write_text(
        {
            "missing-path": "features/a.md\n",
            "local-wrong-scope": "features/a.md\n",
            "duplicate-path": targets + "features/a.md\n",
            "unexpected-path": targets + "features/c.md\n",
        }.get(case, targets),
        encoding="utf-8",
    )
    head = "a" * 40
    state = "未達" if case == "not-achieved" else "達成"
    evidence = "" if not fixed_scope or case in {"legacy", "evidence-missing"} else f"{name} 固定対象証拠: {scope}\n"
    condition = f"{name} 完成条件1: 達成 — 根拠: 受入操作\n"
    if case == "condition-missing":
        condition = ""
    elif case == "condition-duplicate":
        condition *= 2
    elif case == "supplement-failed" or case.startswith("local-"):
        condition = f"{name} 完成条件1: 未達 — 根拠: 動作未達\n"
    elif case == "supplement-unsupported":
        condition = f"{name} 完成条件1: 根拠不足 — 根拠: 観測なし\n"
    elif case == "supplement-unknown":
        condition += f"{name} 完成条件2: 達成 — 根拠: 受入操作\n"
    elif case.startswith("pending-"):
        condition = f"{name} 完成条件1: 根拠不足 — 根拠: 延期: 配布先での起動結果を観測する\n"
    major = f"{name} 完成条件反映1: 達成 — 根拠: 受入操作\n"
    if case == "major-missing":
        major = ""
    elif case == "major-duplicate":
        major *= 2
    elif case in {"major-failed", "local-another-failure"}:
        major = f"{name} 完成条件反映1: 未達 — 根拠: 動作未達\n"
    elif case == "major-unsupported":
        major = f"{name} 完成条件反映1: 根拠不足 — 根拠: 観測なし\n"
    recheck = "要（別の箇所の確認が必要）" if case == "local-recheck" else "不要（判断の前提は変わらない）"
    report.write_text(
        f"レビューHEAD: {head}\n"
        f"再レビュー: {recheck}\n"
        f"{name} 原文要求1「{phrase}」: {state} — 根拠: 受入操作\n"
        f"{name} 引用照合1: 達成 — 根拠: 原文要求1\n" + evidence + condition + major,
        encoding="utf-8",
    )
    arguments = [str(report), str(original)]
    if case not in {"legacy", "origin-only"}:
        selected_head = "b" * 40 if case == "unmatched-head" else head
        arguments.extend(["--review-head", selected_head, "--review-contract", str(contract)])
        if fixed_scope:
            arguments.extend(["--scope", name, str(expected)])
    if case == "pending-observation":
        arguments.append("--pending-observation")
    if case.startswith("local-") and case != "local-no-evidence":
        adoption_head = "b" * 40
        recorded_head = "c" * 40 if case == "local-other-head" else adoption_head
        log_head = "c" * 40 if case == "local-other-log-head" else adoption_head
        log = tmp_path / "verification.md"
        log_row = "2" if case == "local-other-log-condition" else "1"
        if case != "local-missing-log":
            log.write_text(f"検証HEAD: {log_head}\n{name} 完成条件{log_row}: 修正後は利用できた。\n", encoding="utf-8")
        finding = tmp_path / "findings.tsv"
        row = "2" if case == "local-other-condition" else "1"
        wi = "20261128-232501-002.md" if case == "local-other-wi" else name
        response = f"受理した完成条件: {wi} 完成条件{row} @ {recorded_head} — {log}"
        fields = ["1", "exec-review", "対象2件", "片方で機能が使えない", "仕様", response, ""]
        finding.write_text("\t".join(json.dumps(cell, ensure_ascii=False) for cell in fields) + "\n", encoding="utf-8")
        arguments.extend(["--local-fix", str(finding), "1", "--adoption-head", adoption_head])
    original_report = report.read_bytes()
    code = run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=arguments))
    output = capsys.readouterr()
    assert code == int(bool(diagnosis)), output.err
    assert diagnosis in output.err
    assert ("固定した元の対象" in output.out) == (fixed_scope and case in {"actual", "pending-observation", "local-fixed"})
    assert report.read_bytes() == original_report


@pytest.mark.parametrize(
    ("normal", "deferred", "pending", "expected"),
    [(True, False, False, 0), (False, True, True, 0), (False, True, False, 1), (True, True, False, 1)],
)
def test_review_scope_accepts_each_wi_from_a_shared_report(
    tmp_path: pathlib.Path, normal: bool, deferred: bool, pending: bool, expected: int
) -> None:
    normal_wi = tmp_path / "20261129-010001-001.md"
    deferred_wi = tmp_path / "20261129-010002-001.md"
    scope = tmp_path / "scope.txt"
    scope.write_text("source/example.md\n", encoding="utf-8")
    report = tmp_path / "report.md"
    head = "b" * 40
    report.write_text(
        f"レビューHEAD: {head}\n"
        f"{normal_wi.name} 固定対象証拠: {scope}\n"
        f"{normal_wi.name} 完成条件反映1: 達成 — 根拠: 対象を使えた。\n"
        f"{deferred_wi.name} 固定対象証拠: {scope}\n"
        f"{deferred_wi.name} 完成条件反映1: 根拠不足 — 根拠: 延期: 配布先で観測を行う。\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    for wi in (normal_wi, deferred_wi):
        wi.write_text("## 反映内容と反映先\n\n- 対象を使える。\n", encoding="utf-8")
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        + "".join(f"| {wi.name} | 反映1 | 主要完成状態 | 対象を使える。 | 反映内容1 |\n" for wi in (normal_wi, deferred_wi)),
        encoding="utf-8",
    )
    selected = [wi for wi, use in ((normal_wi, normal), (deferred_wi, deferred)) if use]
    arguments = [str(report), *map(str, selected), "--review-head", head, "--review-contract", str(contract)]
    for wi in selected:
        arguments.extend(["--scope", wi.name, str(scope)])
    if pending:
        arguments.append("--pending-observation")
    assert run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=arguments)) == expected

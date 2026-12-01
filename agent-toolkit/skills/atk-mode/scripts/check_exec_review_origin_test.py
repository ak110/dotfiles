import argparse
import pathlib

import pytest
from agent_toolkit._atk import run_script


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
    ],
)
@pytest.mark.parametrize("fixed_scope", [True, False], ids=["fixed-scope", "without-scope"])
def test_review_condition_binding(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str, diagnosis: str, fixed_scope: bool
) -> None:
    if not fixed_scope and case in {"evidence-missing", "missing-path", "duplicate-path", "unexpected-path", "outside-record"}:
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
    elif case == "supplement-failed":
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
    elif case == "major-failed":
        major = f"{name} 完成条件反映1: 未達 — 根拠: 動作未達\n"
    elif case == "major-unsupported":
        major = f"{name} 完成条件反映1: 根拠不足 — 根拠: 観測なし\n"
    report.write_text(
        f"レビューHEAD: {head}\n"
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
    code = run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=arguments))
    output = capsys.readouterr()
    assert code == int(bool(diagnosis)), output.err
    assert diagnosis in output.err
    assert ("固定した元の対象" in output.out) == (fixed_scope and case in {"actual", "pending-observation"})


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

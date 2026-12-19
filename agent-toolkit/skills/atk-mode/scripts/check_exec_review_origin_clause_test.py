import argparse
import hashlib
import json
import pathlib

import pytest
from agent_toolkit._atk import run_script


@pytest.mark.parametrize(
    "case",
    [
        "ファイル",
        "直接",
        "別契約",
        "別HEAD",
        "別WI",
        "検証不足",
        "行不足",
        "行過剰",
        "重複",
        "再レビュー要",
        "未応答",
        "同じHEAD",
        "観測",
        "条件表あり",
    ],
)
def test_clause_only_local_fix(tmp_path: pathlib.Path, case: str) -> None:
    contract = tmp_path / "contract.md"
    result = tmp_path / "result.md"
    findings = tmp_path / "findings.tsv"
    proof = tmp_path / "proof.md"
    head = "a" * 40
    repaired = head if case == "同じHEAD" else "b" * 40
    text = "条項: 競合解消\n内容: 両方を残す\n出典: 計画" if case == "直接" else "## 条項1\n\n両方を残す。\n"
    if case == "条件表あり":
        text += "\n| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        text += "| 20261201-113807-001.md | 1 | 補足条件 | 保存 | 完成条件1 |\n"
    contract.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(text.encode()).hexdigest() if case != "別契約" else "0" * 64
    name = "20261201-113807-001.md" if case == "別WI" else "記録なし"
    label = f"{name} 条項1 契約 {digest}"
    verdict = "" if case == "行不足" else "条項1: 未達 — 根拠: 片方だけ残る\n"
    if case == "行過剰":
        verdict += "条項2: 達成 — 根拠: 保存した\n"
    recheck = "要" if case == "再レビュー要" else "不要"
    result.write_text(f"レビューHEAD: {head}\n前回確認版HEAD: なし\n再レビュー: {recheck}（判定）\n{verdict}", encoding="utf-8")
    revision = head if case == "別HEAD" else repaired
    proof.write_text(f"検証HEAD: {revision}\n{label}: 両方を確認\n" if case != "検証不足" else "", encoding="utf-8")
    marker = " 記録補完" if repaired == head else ""
    row = f"受理した条項: {label}{marker} @ {repaired} — {proof}"
    response = {"重複": f"{row}\n{row}", "未応答": ""}.get(case, row)
    cells = ("1", "exec-review", "保存", "未達", "仕様", response, "")
    findings.write_text("\t".join(json.dumps(cell, ensure_ascii=False) for cell in cells) + "\n", encoding="utf-8")
    args = [
        str(result),
        "--review-head",
        head,
        "--review-contract",
        text if case == "直接" else str(contract),
        "--local-fix",
        str(findings),
        "1",
        "--adoption-head",
        repaired,
    ]
    if case == "観測":
        args.append("--pending-observation")
    status = run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=args))
    assert status == (0 if case in {"ファイル", "直接"} else 1)

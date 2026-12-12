import argparse
import hashlib
import json
import pathlib

import pytest
from agent_toolkit._atk import run_script


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("延期", 0),
        ("全件延期", 0),
        ("公開後", 0),
        ("延期句点", 0),
        ("公開後句点", 0),
        ("空白", 0),
        ("全角コロン", 0),
        ("通常採用", 1),
        ("通常採用句点", 1),
        ("理由なし", 1),
        *((f"{case}/{kind}", 1) for case in ("句点だけ", "類似語") for kind in ("完成条件", "原文要求", "引用照合")),
        ("違う逐語", 1),
        ("未達", 1),
        ("欠落", 1),
        ("重複", 1),
        ("別WI", 1),
        ("参照なし", 1),
        ("余分な延期", 1),
        ("原本にない引用", 1),
        ("別HEAD", 1),
        ("固定対象変更", 1),
        ("局所修正の管理表なし", 1),
    ],
)
def test_origin_acceptance_defers_only_matching_units(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], case: str, expected: int
) -> None:
    case, _, affected_kind = case.partition("/")
    original = tmp_path / "20261201-113807-001.md"
    report = tmp_path / "review.md"
    table = tmp_path / "contract.md"
    fixed = tmp_path / "fixed.txt"
    observed = tmp_path / "observed.txt"
    name = original.name
    quote = "ガイドに操作を書く。Windowsで長押しを確認する。"
    original.write_text(f"## 反映内容と反映先\n\n- {quote}\n\n## ユーザー指摘の逐語引用\n\n> {quote}\n", encoding="utf-8")
    table.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | 反映1 | 主要完成状態 | {quote} | 反映内容1 |\n"
        f"| {name} | 引用1 | 原文照合 | {quote} | 引用1 |\n",
        encoding="utf-8",
    )
    fixed.write_text("docs/guide.md\n", encoding="utf-8")
    observed.write_text("docs/other.md\n" if case == "固定対象変更" else "docs/guide.md\n", encoding="utf-8")
    head = "b" * 40
    qualifier = "公開後" if case in {"公開後", "公開後句点"} else "延期"
    separator = {"延期句点": "。", "公開後句点": "。", "通常採用句点": "。", "空白": " ", "全角コロン": "："}.get(case, ": ")
    deferred = f"{qualifier}{separator}実機更新後に確認する"
    invalid = {"句点だけ": "延期。", "類似語": "延期中。実機更新後に確認する"}.get(case, "")
    wi = "20261201-113807-002.md" if case == "別WI" else name
    unit = "Linuxで長押しを確認する。" if case == "違う逐語" else "Windowsで長押しを確認する。"
    verdict = "未達" if case == "未達" else "根拠不足"
    evidence = "延期: " if case == "理由なし" else invalid if affected_kind == "原文要求" else deferred
    row = f"{wi} 原文要求2「{unit}」: {verdict} — 根拠: {evidence}\n"
    first_verdict = f"根拠不足 — 根拠: {deferred}" if case == "全件延期" else "達成 — 根拠: 記述を確認した"
    extra = {
        "余分な延期": f"{name} 原文要求3「原本にない要求。」: 根拠不足 — 根拠: {deferred}\n",
        "原本にない引用": f"{name} 引用照合2: 根拠不足 — 根拠: {deferred}。原文要求2\n",
    }.get(case, "")
    refs = "原文要求1" if case == "参照なし" else "原文要求1・2"
    condition_evidence = invalid if affected_kind == "完成条件" else deferred
    citation_evidence = invalid if affected_kind == "引用照合" else f"{deferred}。{refs}"
    report.write_text(
        f"レビューHEAD: {head}\n"
        f"{name} 固定対象証拠: {observed}\n"
        f"{name} 完成条件反映1: 根拠不足 — 根拠: {condition_evidence}\n"
        f"{name} 原文要求1「ガイドに操作を書く。」: {first_verdict}\n"
        f"{name} 引用照合1: 根拠不足 — 根拠: {citation_evidence}\n"
        + row * (0 if case == "欠落" else 2 if case == "重複" else 1)
        + extra,
        encoding="utf-8",
    )
    argv = [
        str(report),
        str(original),
        "--review-head",
        "a" * 40 if case == "別HEAD" else head,
        "--review-contract",
        str(table),
        "--scope",
        name,
        str(fixed),
    ]
    if case not in {"通常採用", "通常採用句点"}:
        argv.append("--pending-observation")
    if case == "局所修正の管理表なし":
        argv.extend(["--local-fix", str(table), "1", "--adoption-head", "a" * 40])
    original_result = report.read_bytes()
    request = argparse.Namespace(script_name="check-exec-review-origin", script_args=argv)
    status = run_script.dispatch(request)
    err = capsys.readouterr().err
    assert status == expected, err
    if case == "類似語":
        assert "コロン、空白、句点" in err
    assert report.read_bytes() == original_result


@pytest.mark.parametrize(("head", "expected"), [("b" * 40, 0), ("c" * 40, 1)])
def test_raw_adoption_checks_head_without_condition_table(tmp_path: pathlib.Path, head: str, expected: int) -> None:
    original = tmp_path / "20261201-113807-001.md"
    report = tmp_path / "review.md"
    original.write_text("# 原文\n\n長押しを確認する。\n", encoding="utf-8")
    report.write_text(
        f"レビューHEAD: {'b' * 40}\n{original.name} 原文要求1「長押しを確認する。」: 達成 — 根拠: 検証した\n",
        encoding="utf-8",
    )
    args = [str(report), str(original), "--review-head", head]
    assert run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=args)) == expected


@pytest.mark.parametrize(
    ("case", "diagnostic"),
    [
        ("both", ""),
        ("proof-only", ""),
        ("proof-adopt", "完成条件2: 根拠不足"),
        ("proof-unmet-clause", "根拠不足"),
        ("proof-unmarked-clause", "記録補完"),
        ("proof-missing-clause", "達成していない条項: 3"),
        ("proof-wrong-digest", "契約・HEADが異なる"),
        ("clause-proof-missing", "達成していない条項: 3"),
        ("wrong-digest", "契約・HEADが異なる"),
        ("wrong-clause", "契約・HEADが異なる"),
        ("wrong-wi", "契約・HEADが異なる"),
        ("wrong-head", "契約・HEADが異なる"),
        ("wrong-proof-label", "条項の検証記録が無い"),
        ("no-original-clause", "条項の判定行の過不足"),
        ("duplicate-original-clause", "条項の判定行の過不足"),
        ("review-required", "再レビュー不要"),
        ("unanswered", "未応答"),
        ("adopt", "達成していない条項: 3"),
    ],
)
def test_pending_observation_with_accepted_local_condition_and_clause(tmp_path, capsys, case, diagnostic):
    original = tmp_path / "20261201-113807-001.md"
    report = tmp_path / "review.md"
    contract = tmp_path / "contract.md"
    verification = tmp_path / "verification.md"
    findings = tmp_path / "findings.tsv"
    name = original.name
    head, repaired = "a" * 40, "b" * 40
    proof = case.startswith("proof-")
    if proof:
        repaired = head
    steps = ["修正した入口で確認する。", "配布してから確認する。"]
    original.write_text(f"# 受入\n\n## 完成条件\n\n1. {steps[0]}\n2. {steps[1]}\n", encoding="utf-8")
    table = (
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | 1 | 補足条件 | {steps[0]} | 完成条件1 |\n"
        f"| {name} | 2 | 補足条件 | {steps[1]} | 完成条件2 |\n"
        "\n## 条項3\n\n修正した利用ガイドから入口へ進める。\n"
    )
    contract.write_text(table, encoding="utf-8")
    digest = hashlib.sha256(table.encode()).hexdigest()
    clause = "条項3: 未達 — 根拠: 入口が説明されていない\n"
    condition = "根拠不足 — 根拠: 比較記録なし" if proof else "未達 — 根拠: 操作不能"
    if proof:
        clause = (
            "条項3: 達成 — 根拠: 案内どおり起動できた\n" if case == "proof-adopt" else "条項3: 根拠不足 — 根拠: 起動記録なし\n"
        )
        if case == "proof-unmet-clause":
            clause = "条項3: 未達 — 根拠: 起動できない\n"
    recheck = "要（別の結果を検収する）" if case == "review-required" else "不要（評価の前提は同じ）"
    report.write_text(
        f"レビューHEAD: {head}\n前回確認版HEAD: なし\n再レビュー: {recheck}\n"
        f"{name} 完成条件1: {condition}\n"
        f"{name} 完成条件2: 根拠不足 — 根拠: 公開後: 公開担当が配布後に確かめる\n"
        + clause
        * (0 if case == "no-original-clause" else 2 if case == "duplicate-original-clause" else 1),
        encoding="utf-8",
    )
    label = f"{name} 条項3 契約 {digest}"
    row_label = {
        "wrong-digest": label.replace(digest, "0" * 64),
        "wrong-clause": label.replace("条項3", "条項2"),
        "wrong-wi": label.replace(name, "20261201-113807-002.md"),
    }.get(case.removeprefix("proof-"), label)
    proof_label = label.replace("条項3", "条項2") if case == "wrong-proof-label" else label
    verification.write_text(
        f"検証HEAD: {repaired}\n{name} 完成条件1: 修正後の操作が成功した\n{proof_label}: ガイドの案内から起動できた\n",
        encoding="utf-8",
    )
    marker = " 記録補完" if proof else ""
    rows = f"受理した完成条件: {name} 完成条件1{marker} @ {repaired} — {verification}"
    if case not in {"clause-proof-missing", "proof-missing-clause", "proof-adopt"}:
        if case == "proof-unmarked-clause":
            marker = ""
        clause_head = head if case == "wrong-head" else repaired
        rows += f"\n受理した条項: {row_label}{marker} @ {clause_head} — {verification}"
    findings.write_text(
        "\t".join(
            json.dumps(cell, ensure_ascii=False)
            for cell in ("1", "exec-review", "入口", "未達", "仕様", "" if case == "unanswered" else rows, "")
        )
        + "\n",
        encoding="utf-8",
    )
    argv = [
        str(report),
        str(original),
        "--review-head",
        head,
        "--review-contract",
        str(contract),
        "--local-fix",
        str(findings),
        "1",
        "--adoption-head",
        repaired,
    ]
    if case not in {"adopt", "proof-adopt"}:
        argv.append("--pending-observation")
    source = report.read_bytes()
    request = argparse.Namespace(script_name="check-exec-review-origin", script_args=argv)
    status = run_script.dispatch(request)
    output = capsys.readouterr()
    assert status == bool(diagnostic), output.err
    assert diagnostic in output.err
    assert report.read_bytes() == source

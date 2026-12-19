import argparse
import json
import pathlib

import pytest
from agent_toolkit._atk import outcome, run_script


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
    assert "判定行の雛形を出せない" in capsys.readouterr().err


def _run(*args: str) -> int:
    return run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=list(args)))


@pytest.mark.parametrize(("prelude", "status"), [("警告", 0), ("余分な行", 1), ("警告だけ", 0)])
def test_template_accepts_wi_show_output_with_atk_warnings_only(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], prelude: str, status: int
) -> None:
    """標準エラーをまとめて保存した`atk wi show`の出力を原本に渡しても、警告の組だけなら雛形を出す。

    見出しの無い警告だけの原本は、変更前と同じく前置きを除かずに扱い、例外で落ちない。
    pyfltr: allow-comment
    """
    outcome.report_warning(
        "ローカルのWIを表示するため、結果が古い可能性がある。裏の最終取得: 未取得",
        next_action="最新の一覧が必要なら --pull を指定する",
    )
    warning = capsys.readouterr().err
    original = tmp_path / "20261201-160001-001.md"
    display = (
        f"## target_repo: github.com/example/repo\n### {original.name} [processing]\n"
        + "---\ntype: awi\nsource: fixture\n---\n# 原本\n\n"
        + "## 反映内容と反映先\n\n- 公開操作を追加する。\n\n## 完成条件\n\n1. 操作の結果を返す。\n"
    )
    prefixed = {"警告": warning + display, "余分な行": "余分な行\n" + display, "警告だけ": warning.removesuffix("\n")}
    original.write_text(prefixed[prelude], encoding="utf-8")
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {original.name} | 1 | 補足条件 | 操作の結果を返す。 | 完成条件1 |\n"
        f"| {original.name} | 反映1 | 主要完成状態 | 公開操作を追加する。 | 反映内容1 |\n",
        encoding="utf-8",
    )
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == status
    captured = capsys.readouterr()
    if status == 0:
        assert captured.out.splitlines() == [
            f"{original.name} 完成条件{number}: 未達 — 根拠: 未記入" for number in ("1", "反映1")
        ]
    else:
        assert "frontmatterが本文の先頭に無い" in captured.err


def _quoted_original(path: pathlib.Path) -> pathlib.Path:
    path.write_text(
        "## 反映内容と反映先\n\n- 料金を計算する。\n\n## 完成条件\n\n1. 料金を返す。\n\n"
        "## ユーザー発言の逐語引用\n\n次はユーザーの発話。\n\n> 誤差の少ない料金計算にして。結果は画面に出して。\n",
        encoding="utf-8",
    )
    return path


def _quoted_contract(path: pathlib.Path, name: str, supplement: str) -> pathlib.Path:
    path.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | Q1 | 原文照合 | 発話の前置き | 引用1 |\n"
        f"| {name} | Q2 | 原文照合 | 料金の計算と表示 | 引用2 |\n"
        f"| {name} | 1 | 補足条件 | {supplement} | 完成条件1 |\n"
        f"| {name} | 反映1 | 主要完成状態 | 料金を計算する。 | 反映内容1 |\n",
        encoding="utf-8",
    )
    return path


def _filled(template: str) -> str:
    rows = []
    for line in template.splitlines():
        line = line.replace("未達 — 根拠: 未記入", "達成 — 根拠: 受入操作で確認した")
        if " 引用照合1:" in line:
            line = line.replace("受入操作で確認した", "原文要求1")
        elif " 引用照合2:" in line:
            line = line.replace("受入操作で確認した", "原文要求2・3")
        rows.append(line)
    return "\n".join(rows) + "\n"


def test_template_with_quote_blocks_passes_once_only_verdicts_are_filled(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _quoted_original(tmp_path / "20261204-190229-001.md")
    contract = _quoted_contract(tmp_path / "contract.md", original.name, "料金を返す。")
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == 0
    template = capsys.readouterr().out
    name = original.name
    assert f"{name} 原文要求1「次はユーザーの発話。」: 未達 — 根拠: 未記入" in template
    assert f"{name} 原文要求3「結果は画面に出して。」: 未達 — 根拠: 未記入" in template
    assert f"{name} 引用照合2: 未達 — 根拠: 未記入" in template
    head = "a" * 40
    report = tmp_path / "report.md"
    report.write_text(f"レビューHEAD: {head}\n" + _filled(template), encoding="utf-8")
    verify = [str(report), str(original), "--review-head", head, "--review-contract", str(contract)]
    assert _run(*verify) == 0, capsys.readouterr().err
    capsys.readouterr()
    report.write_text(f"レビューHEAD: {head}\n" + _filled(template).replace("原文要求2・3", "原文要求2〜3"), encoding="utf-8")
    assert _run(*verify) == 0, capsys.readouterr().err
    capsys.readouterr()
    report.write_text(f"レビューHEAD: {head}\n" + _filled(template).replace("原文要求2・3", "原文要求2"), encoding="utf-8")
    assert _run(*verify) == 1
    assert "根拠から読んだ原文要求の番号は2" in capsys.readouterr().err


def test_review_rejects_grouped_condition_lines_and_renamed_supplement_rows(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _quoted_original(tmp_path / "20261204-190229-001.md")
    contract = _quoted_contract(tmp_path / "contract.md", original.name, "料金を返す。")
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == 0
    filled = _filled(capsys.readouterr().out)
    name = original.name
    head = "a" * 40
    report = tmp_path / "report.md"
    verify = [str(report), str(original), "--review-head", head, "--review-contract", str(contract)]
    grouped = filled.replace(f"{name} 完成条件1:", f"{name} 完成条件1・反映1:")
    report.write_text(f"レビューHEAD: {head}\n{grouped}", encoding="utf-8")
    assert _run(*verify) == 1
    assert "前回受理: <返却ファイル>:<行>" in capsys.readouterr().err
    renamed = filled.replace(f"{name} 完成条件反映1:", f"{name} 原文要求R1:")
    report.write_text(f"レビューHEAD: {head}\n{renamed}", encoding="utf-8")
    assert _run(*verify) == 1
    assert "`完成条件R1`の名前で書く" in capsys.readouterr().err


def test_template_accepts_copy_with_the_referenced_file_name(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    name = "20261204-190229-001.md"
    (tmp_path / "queue").mkdir()
    referenced = _quoted_original(tmp_path / "queue" / name)
    copy_directory = tmp_path / "copy"
    copy_directory.mkdir()
    copy = copy_directory / name
    copy.write_text(referenced.read_text(encoding="utf-8"), encoding="utf-8")
    contract = _quoted_contract(tmp_path / "contract.md", name, f"参照: {referenced}「完成条件」項目1")
    assert _run("--emit-template", "--review-contract", str(contract), str(copy)) == 0
    assert f"{name} 完成条件1: 未達 — 根拠: 未記入" in capsys.readouterr().out
    extra = _quoted_original(copy_directory / "20261101-000000-000.md")
    assert _run("--emit-template", "--review-contract", str(contract), str(copy), str(extra)) == 1
    missing_rows = capsys.readouterr().err
    assert "20261101-000000-000.md: 主要完成状態 0/0件、補足条件 0/1件" in missing_rows
    assert "保存し直して" not in missing_rows
    renamed = copy_directory / "wi-190229-detail.md"
    copy.rename(renamed)
    assert _run("--emit-template", "--review-contract", str(contract), str(renamed)) == 1
    error = capsys.readouterr().err
    assert str(referenced) in error and str(renamed) in error


@pytest.mark.parametrize("missing_zero", [False, True])
def test_review_binds_verdict_zero_to_the_original(tmp_path: pathlib.Path, capsys, missing_zero: bool) -> None:
    original = tmp_path / "20261202-200840-001.md"
    name = original.name
    head = "a" * 40
    conditions = range(15)
    original.write_text(
        "## 完成条件\n\n" + "".join(f"{number}. 条件{number}。\n" for number in conditions),
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | R1 | 主要完成状態 | 条件を照合する。 | 本文 |\n"
        + "".join(f"| {name} | {number} | 補足条件 | 条件{number}。 | 完成条件{number} |\n" for number in conditions),
        encoding="utf-8",
    )
    report = tmp_path / "report.md"
    report.write_text(
        f"レビューHEAD: {head}\n"
        f"{name} 完成条件R1: 達成 — 根拠: 受入操作\n"
        + "".join(
            f"{name} 完成条件{number}: 達成 — 根拠: 観測{number}\n" for number in conditions if number != 0 or not missing_zero
        ),
        encoding="utf-8",
    )
    arguments = [str(report), str(original), "--review-contract", str(contract), "--review-head", head]
    code = run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=arguments))
    captured = capsys.readouterr()
    assert code == int(missing_zero)
    if missing_zero:
        assert "完成条件0: 判定が無いか重複" in captured.err
    else:
        assert "条件別判定がそろっている" in captured.out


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
        ("short-head", "短縮OID（aaaaaaaaa）"),
        ("missing-path", "不足 1件"),
        ("duplicate-path", "実物の対応に重複 1件"),
        ("unexpected-path", "余分 1件"),
        ("condition-missing", "完成条件1: 判定が無いか重複"),
        ("condition-duplicate", "完成条件1: 判定が無いか重複"),
        ("not-achieved", "原文要求1: 重複または未達"),
        ("outside-record", "正式な返却と同じディレクトリ"),
        ("local-fixed", ""),
        ("proof-only", ""),
        ("proof-no-marker", "記録補完"),
        ("proof-unmet", "根拠不足"),
        ("proof-stale", "最新の実行レビュー"),
        ("proof-wrong-scope", "不足 1件"),
        ("local-reused-first", ""),
        ("local-reused-repeat", "前のラウンドの再確認待ち"),
        ("local-no-evidence", "完成条件1: 未達"),
        ("local-other-head", "修正後証拠の条件・HEAD"),
        ("local-other-log-head", "修正後HEADと条件の検証記録が無い"),
        ("local-other-condition", "修正後証拠の条件・HEAD"),
        ("local-other-log-condition", "修正後HEADと条件の検証記録が無い"),
        ("local-other-wi", "この採用対象の受理した完成条件が無い"),
        ("local-missing-log", "修正後HEADと条件の検証記録が無い"),
        ("local-recheck", "再レビュー不要が独立コンテキストレビューの返却で確定していない"),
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
        "proof-wrong-scope",
    }:
        pytest.skip("固定対象を照合する場合だけ対象一覧を必要とする")
    name = "20261128-232501-001.md"
    original = tmp_path / name
    phrase = "対象2件から機能を利用できる。"
    original.write_text(
        f"---\ntype: awi\nsource: process-wi\n---\n\n"
        f"## 反映内容と反映先\n\n- {phrase}\n\n## 完成条件\n\n1. {phrase}\n\n## ユーザー発言の逐語引用\n\n> {phrase}\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {name} | 反映1 | 主要完成状態 | {phrase} | 反映内容1 |\n"
        f"| {name} | 1 | 補足条件 | {phrase} | 完成条件1 |\n"
        f"| {name} | 引用1 | 原文照合 | {phrase} | {name} 引用1 |\n",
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
            "proof-wrong-scope": "features/a.md\n",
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
    elif case in {"supplement-failed", "proof-unmet"} or case.startswith("local-"):
        condition = f"{name} 完成条件1: 未達 — 根拠: 動作未達\n"
    elif case == "supplement-unsupported" or case.startswith("proof-"):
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
    prior = "なし" if case == "local-reused-first" else "b" * 40
    report.write_text(
        f"レビューHEAD: {head[:9] if case == 'short-head' else head}\n"
        f"前回確認版HEAD: {prior}\n"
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
    proof = case.startswith("proof-")
    if proof or (case.startswith("local-") and case != "local-no-evidence"):
        adoption_head = head if proof else "b" * 40
        recorded_head = "c" * 40 if case == "local-other-head" else adoption_head
        log_head = "c" * 40 if case == "local-other-log-head" else adoption_head
        log = tmp_path / "verification.md"
        log_row = "2" if case == "local-other-log-condition" else "1"
        if case != "local-missing-log":
            log.write_text(f"検証HEAD: {log_head}\n{name} 完成条件{log_row}: 修正後は利用できた。\n", encoding="utf-8")
        finding = tmp_path / "findings.tsv"
        row = "2" if case == "local-other-condition" else "1"
        wi = "20261128-232501-002.md" if case == "local-other-wi" else name
        marker = " 記録補完" if proof and case != "proof-no-marker" else ""
        response = f"受理した完成条件: {wi} 完成条件{row}{marker} @ {recorded_head} — {log}"
        number = "2" if case.startswith("local-reused-") else "1"
        records = [["1", "exec-review", "旧指摘", "別件の初回", "仕様", "不要判定により終了", ""]] if number == "2" else []
        records.append([number, "exec-review", "対象2件", "片方で機能が使えない", "仕様", response, ""])
        if case == "proof-stale":
            records.append(["2", "exec-review", "再確認", "別件", "仕様", "確認済み", ""])
        finding.write_text(
            "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in fields) + "\n" for fields in records),
            encoding="utf-8",
        )
        arguments.extend(["--local-fix", str(finding), number, "--adoption-head", adoption_head])
    original_report = report.read_bytes()
    code = run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=arguments))
    output = capsys.readouterr()
    assert code == int(bool(diagnosis)), output.err
    assert diagnosis in output.err
    assert ("固定した元の対象" in output.out) == (
        fixed_scope and case in {"actual", "pending-observation", "local-fixed", "local-reused-first", "proof-only"}
    )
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


@pytest.mark.parametrize(
    ("defect", "diagnosis"),
    [
        ("", ""),
        ("no-major", "主要完成状態 0/1件"),
        ("no-supplement", "補足条件 0/1件"),
        ("no-exclusion", "原文単位ごとの除外が無い"),
        ("wrong-quote", "逐語・達成判定を照合できない"),
        ("no-verdict", "判定が無いか重複している"),
        ("no-raw", "原文形式の本文に一致する原文要求の達成行が無い"),
    ],
)
def test_mixed_wi_formats_bind_only_explicit_conditions_and_keep_legacy_quotes(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], defect: str, diagnosis: str
) -> None:
    raw, modern, legacy = (tmp_path / f"20261130-102047-00{index}.md" for index in (1, 2, 3))
    raw.write_text("---\ntype: awi\n---\n\n# 後始末\n\n残る作業を確認する。\n", encoding="utf-8")
    modern.write_text(
        "---\ntype: awi\nsource: process-wi\n---\n\n## 反映内容と反映先\n\n- 検査する。\n",
        encoding="utf-8",
    )
    legacy.write_text(
        "# 目的\n\nユーザーの発話（統括会話 claude:example、2026-11-30）:\n"
        "- 「起動部分を分けて。」\n- 「キャッシュを移して。」\n- 統括の提案に「OK」。\n"
        "\n## 完成条件\n\n1. 起動できる。\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    major = f"| {modern.name} | 反映1 | 主要完成状態 | 検査する。 | 反映内容1 |\n"
    supplement = f"| {legacy.name} | 1 | 補足条件 | 起動できる。 | 完成条件1 |\n"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        + ("" if defect == "no-major" else major)
        + ("" if defect == "no-supplement" else supplement)
        + f"| {legacy.name} | 引用1 | 原文照合 | 起動部分を分けて。 | 引用1 |\n"
        + f"| {legacy.name} | 引用2 | 原文照合 | 割当外 | 引用2 |\n",
        encoding="utf-8",
    )
    report = tmp_path / "review.md"
    head = "a" * 40
    quote = "別の提案。" if defect == "wrong-quote" else "起動部分を分けて。"
    report.write_text(
        f"レビューHEAD: {head}\n"
        f"{legacy.name} 引用照合1: 達成 — 根拠: 原文要求1\n"
        f"{legacy.name} 原文要求1「{quote}」: 達成 — 根拠: 起動の試験\n"
        f"{legacy.name} 引用照合2: 除外 — 根拠: キャッシュは別の割当\n"
        + ("" if defect == "no-exclusion" else f"{legacy.name} 引用除外2.1: 割当外 — 根拠: キャッシュの別担当\n")
        + f"{modern.name} 完成条件反映1: 達成 — 根拠: 検査の試験\n"
        + ("" if defect == "no-verdict" else f"{legacy.name} 完成条件1: 達成 — 根拠: 起動の試験\n")
        + ("" if defect == "no-raw" else f"{raw.name} 原文要求1「残る作業を確認する。」: 達成 — 根拠: 作業記録\n"),
        encoding="utf-8",
    )
    args = [str(report), str(raw), str(modern), str(legacy), "--review-head", head, "--review-contract", str(contract)]
    assert run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=args)) == bool(diagnosis)
    assert diagnosis in capsys.readouterr().err


@pytest.mark.parametrize("omit", ["", "outer", "inside"])
@pytest.mark.parametrize("log_separator", ["\n", "\f", "\u2028"])
def test_cli_accepts_one_background_row_per_fence_without_skipping_actual_requests(
    tmp_path, capsys, omit, log_separator
) -> None:
    original = tmp_path / "20261203-113555-001.md"
    name = original.name
    original.write_text(
        "---\ntype: awi\nsource: fix\n---\n\n"
        "## 反映内容と反映先\n\n- 既存操作と保存先を検査する。\n\n"
        "## ユーザー発言の逐語引用\n\n"
        "> 最初の操作を保つ。\n\n"
        "```\nログ一行目。次の詳細。\n\nStack trace. With details!\n```\n\n"
        f"~~~~text\n保存先を示す。\n\n```console\nINFO. Detail!{log_separator}再取得。\n```\n\n"
        "戻る操作を確認する。\n~~~~\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        + f"| {name} | R1 | 主要完成状態 | 既存操作と保存先を検査する。 | 反映内容1 |\n"
        + "".join(f"| {name} | Q{i} | 原文照合 | 既存の記録・操作 | 引用{i} |\n" for i in (1, 2, 3)),
        encoding="utf-8",
    )
    report = tmp_path / "review.md"
    head = "a" * 40
    rows = [
        f"レビューHEAD: {head}",
        f"{name} 完成条件R1: 達成 — 根拠: 試験",
        f"{name} 引用照合1: 達成 — 根拠: 原文要求1",
        f"{name} 引用照合2: 除外 — 根拠: 添付ログ",
        f"{name} 引用除外2.1: 背景 — 根拠: 添付ログ",
        f"{name} 引用照合3: 達成 — 根拠: 原文要求2・3",
        f"{name} 引用除外3.2: 背景 — 根拠: 添付ログ",
        f"{name} 原文要求2「保存先を示す。」: 達成 — 根拠: 試験",
    ]
    if omit != "outer":
        rows.append(f"{name} 原文要求1「最初の操作を保つ。」: 達成 — 根拠: 試験")
    if omit != "inside":
        rows.append(f"{name} 原文要求3「戻る操作を確認する。」: 達成 — 根拠: 試験")
    report.write_text("\n".join(rows) + "\n", encoding="utf-8")
    args = [str(report), str(original), "--review-head", head, "--review-contract", str(contract)]
    assert run_script.dispatch(argparse.Namespace(script_name="check-exec-review-origin", script_args=args)) == bool(omit)
    diagnostic = capsys.readouterr().err
    if omit:
        number = 1 if omit == "outer" else 3
        assert f"原文要求{number}" in diagnostic
    else:
        assert diagnostic == ""


_EXPECTED_CATEGORIES: dict[str, tuple[str, dict[str, bool | str]]] = {
    "失効": ("未達", {"完成条件": True, "引用除外": True}),
    "割当外": ("未達", {"完成条件": False, "引用除外": True}),
    "背景": ("未達", {"完成条件": False, "引用除外": True}),
    "reject": ("未達", {"完成条件": True, "引用除外": True}),
    "延期": ("根拠不足", {"完成条件": "pending", "引用除外": False}),
    "公開後": ("根拠不足", {"完成条件": "pending", "引用除外": False}),
    "任意の判断材料": ("根拠不足", {"完成条件": True, "引用除外": False}),
}


def _categorized_report(template: str, name: str, category: str, verdict: str, kind: str) -> str:
    evidence = f"{category}: /x/plan.md 実施内容"
    rows = []
    for line in _filled(template).splitlines():
        label = line.split(": ", 1)[0]
        if " 完成条件" in label and (kind == "完成条件" or category == "reject"):
            line = f"{label}: {verdict} — 根拠: {evidence}"
        elif kind == "引用除外" and " 原文要求" in label:
            continue
        elif kind == "引用除外" and " 引用照合" in label:
            number = label.rsplit("引用照合", 1)[1]
            rows.append(f"{label}: 除外 — 根拠: 引用除外{number}")
            line = f"{name} 引用除外{number}: {category} — 根拠: {evidence}"
        rows.append(line)
    return "\n".join(rows) + "\n"


def test_verdict_table_categories_match_what_the_check_accepts(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _quoted_original(tmp_path / "20261204-190229-001.md")
    contract = _quoted_contract(tmp_path / "contract.md", original.name, "料金を返す。")
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == 0
    template = capsys.readouterr().out
    head = "a" * 40
    report = tmp_path / "report.md"
    verify = [str(report), str(original), "--review-head", head, "--review-contract", str(contract)]
    for category, (verdict, kinds) in _EXPECTED_CATEGORIES.items():
        for kind, accepted in kinds.items():
            report.write_text(
                f"レビューHEAD: {head}\n" + _categorized_report(template, original.name, category, verdict, kind),
                encoding="utf-8",
            )
            code = _run(*verify)
            error = capsys.readouterr().err
            assert code == (0 if accepted is True else 1), (category, kind, error)
            if accepted == "pending":
                assert _run(*verify, "--pending-observation") == 0, (category, kind, capsys.readouterr().err)
                capsys.readouterr()


def test_partial_reject_is_refused_with_the_wi_name(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = _quoted_original(tmp_path / "20261204-190229-001.md")
    contract = _quoted_contract(tmp_path / "contract.md", original.name, "料金を返す。")
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == 0
    filled = _filled(capsys.readouterr().out)
    name = original.name
    head = "a" * 40
    report = tmp_path / "report.md"
    partial = filled.replace(
        f"{name} 完成条件1: 達成 — 根拠: 受入操作で確認した", f"{name} 完成条件1: 未達 — 根拠: reject: /x/plan.md 実施内容"
    )
    report.write_text(f"レビューHEAD: {head}\n{partial}", encoding="utf-8")
    assert _run(str(report), str(original), "--review-head", head, "--review-contract", str(contract)) == 1
    error = capsys.readouterr().err
    assert name in error
    assert "全体を不採用にしたWIだけ" in error


def _raw_review_inputs(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    original = tmp_path / "20261216-095237-001.md"
    original.write_text(
        "---\ntype: awi\n---\n# 原本\n\n操作: 起動する。停止する。\n\n## ユーザー発言の逐語引用\n\n> 状態を示す。\n",
        encoding="utf-8",
    )
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {original.name} | 引用1 | 原文照合 | 状態を示す。 | 引用1 |\n",
        encoding="utf-8",
    )
    return original, contract


@pytest.mark.parametrize("with_clause", [False, True])
def test_raw_template_keeps_quoted_and_body_numbering(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], with_clause: bool
) -> None:
    original, contract = _raw_review_inputs(tmp_path)
    if with_clause:
        with contract.open("a", encoding="utf-8") as stream:
            stream.write("\n## 条項1\n\n対象を限定する。\n")
    assert _run("--emit-template", "--review-contract", str(contract), str(original)) == 0
    rows = capsys.readouterr().out
    clauses = ["条項1: 未達 — 根拠: 未記入"] if with_clause else []
    assert rows.splitlines() == clauses + [
        f"{original.name} 原文要求1「状態を示す。」: 未達 — 根拠: 未記入",
        f"{original.name} 原文要求2「操作: 起動する。」: 未達 — 根拠: 未記入",
        f"{original.name} 原文要求3「停止する。」: 未達 — 根拠: 未記入",
        f"{original.name} 引用照合1: 未達 — 根拠: 未記入",
    ]
    report = tmp_path / "report.md"
    report.write_text(
        f"レビューHEAD: {'a' * 40}\n" + rows.replace("未達 — 根拠: 未記入", "達成 — 根拠: 試験・原文要求1"),
        encoding="utf-8",
    )
    assert _run(str(report), str(original), "--review-contract", str(contract), "--review-head", "a" * 40) == 0


@pytest.mark.parametrize(
    "case",
    [
        "changed-head",
        "record-only",
        "no-evidence",
        "wrong-head",
        "wrong-evidence-head",
        "wrong-wi",
        "wrong-original",
        "wrong-proof",
        "duplicated-proof",
        "duplicate-claim",
        "duplicate-row",
        "missing-row",
        "missing-other-row",
        "bad-number",
        "stale-round",
        "unanswered",
        "required-review",
        "duplicate-review",
        "hidden-review",
        "quoted",
        "corrected-as-quote",
        "hides-row",
        "same-head-unmet",
        "same-head-no-marker",
        "wrong-scope",
    ],
)
def test_raw_local_fix_is_bound_to_review_and_evidence(tmp_path: pathlib.Path, case: str) -> None:
    original, contract = _raw_review_inputs(tmp_path)
    name = original.name
    head = "a" * 40
    revised = head if case in {"record-only", "same-head-unmet", "same-head-no-marker"} else "b" * 40
    record = tmp_path / "proof.md"
    proof_label = f"{name} 原文要求{3 if case == 'wrong-proof' else 2}"
    proof = f"{proof_label}: 操作確認\n"
    if case != "no-evidence":
        record.write_text(
            f"検証HEAD: {'c' * 40 if case == 'wrong-evidence-head' else revised}\n"
            + proof * (2 if case == "duplicated-proof" else 1),
            encoding="utf-8",
        )
    report = tmp_path / "report.md"
    original_status = "根拠不足" if case in {"record-only", "same-head-no-marker"} else "未達"
    body = "停止する。" if case == "wrong-original" else "操作: 起動する。"
    corrected = f"{name} 原文要求2「{body}」: {original_status} — 根拠: 確認できない"
    quoted = f"{name} 引用照合1: 達成 — 根拠: 原文要求{2 if case == 'corrected-as-quote' else 1}"
    return_rows = [
        f"レビューHEAD: {head}",
        "前回確認版HEAD: なし",
        f"再レビュー: {'要' if case == 'required-review' else '不要'}（判断の前提は変わらない）",
        f"{name} 原文要求1「状態を示す。」: 達成 — 根拠: 試験",
        quoted,
    ]
    if case == "duplicate-review":
        return_rows.append(return_rows[2])
    if case == "hidden-review":
        return_rows[2:3] = ["~~~", return_rows[2], "~~~"]
    if case not in {"missing-row", "hides-row"}:
        return_rows.append(corrected)
    if case == "hides-row":
        return_rows.extend(["```", corrected, "```"])
    if case == "duplicate-row":
        return_rows.append(corrected)
    if case != "missing-other-row":
        return_rows.append(f"{name} 原文要求3「停止する。」: 達成 — 根拠: 試験")
    report.write_text("\n".join(return_rows), encoding="utf-8")
    marker = " 記録補完" if case in {"record-only", "same-head-unmet"} else ""
    proof_name = "20261216-095237-002.md" if case == "wrong-wi" else name
    index = {"quoted": 1, "bad-number": 4}.get(case, 2)
    proof_head = "c" * 40 if case == "wrong-head" else revised
    response = f"受理した原文要求: {proof_name} 原文要求{index}{marker} @ {proof_head} — {record}"
    if case == "duplicate-claim":
        response += "\n" + response
    findings = [["1", "exec-review", "対象", "見つかった問題", "仕様", "" if case == "unanswered" else response, ""]]
    if case == "stale-round":
        findings.append(["2", "exec-review", "別の対象", "後続の問題", "仕様", "解消", ""])
    table = tmp_path / "findings.tsv"
    table.write_text(
        "".join("\t".join(json.dumps(cell, ensure_ascii=False) for cell in cells) + "\n" for cells in findings),
        encoding="utf-8",
    )
    args = [str(report), str(original), "--review-contract", str(contract), "--review-head", head]
    original_report = report.read_bytes()
    if case == "wrong-scope":
        scope = tmp_path / "scope.txt"
        scope.write_text("source/example.md\n", encoding="utf-8")
        args.extend(["--scope", name, str(scope)])
    assert _run(*args) == (0 if case == "missing-row" else 1)
    assert _run(*args, "--local-fix", str(table), "1", "--adoption-head", revised) == (
        0 if case in {"changed-head", "record-only"} else 1
    )
    assert report.read_bytes() == original_report

import json
import pathlib

import check_exec_review_return

_HEAD = "0" * 40
_START = "1" * 40


def _original(tmp_path, recurrence: str, start: str = _START) -> str:
    original = tmp_path / "result.md"
    original.write_text(
        "\n".join(
            [
                "状態: completed",
                f"レビューHEAD: {_HEAD}",
                "未解決の指摘数: 0",
                "読者別探索: 文章成果物なし",
                f"再発防止観点: {recurrence}",
                f"レビュー開始時点: {start}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return str(original)


def test_accepts_the_same_return_as_the_receiver(tmp_path, capsys):
    record = tmp_path / "scan.md"
    record.write_text("git grep -l 観点 終了コード1\n", encoding="utf-8")
    original = _original(tmp_path, f"確認済み（{record}）")
    assert check_exec_review_return.main([original, "--cwd", str(tmp_path), "--start-head", _START]) == 0
    assert "合格" in capsys.readouterr().out


def test_rejects_with_the_receivers_reason(tmp_path, capsys):
    """受理されなかった返却の形（走査記録の無い申告と、入力と違う開始時点）を返却の前に見つける。  pyfltr: allow-comment"""
    original = _original(tmp_path, "確認済み（/nonexistent/scan.md）", start="1" * 9 + "2" * 31)
    assert check_exec_review_return.main([original, "--cwd", str(tmp_path), "--start-head", _START]) == 1
    error = capsys.readouterr().err
    assert "再発防止観点" in error and "開始時のHEAD" in error


def test_unreadable_original_fails(tmp_path):
    assert check_exec_review_return.main([str(tmp_path / "missing.md")]) == 2


def test_clause_verdicts_and_all_plans_are_read(tmp_path, capsys):
    original = _original(tmp_path, "該当文書なし（git grep 終了1）")
    plans = [tmp_path / f"plan-{index}.md" for index in (1, 2)]
    for plan in plans:
        plan.write_text(
            f"---\nlaunch_route: implement\ntarget_repo: {tmp_path}\nrelated_wis: []\n---\n\n# 条項\n", encoding="utf-8"
        )
    plans[1].with_suffix(".exec-review.tsv").touch()
    contract = tmp_path / "review-contract.md"
    contract.write_text("## 条項1\n対象\n## 条項2\n対象\n", encoding="utf-8")
    args = [original, "--cwd", str(tmp_path), "--review-contract", str(contract)]
    assert check_exec_review_return.main([*args, "--plan", str(plans[0]), "--plan", str(plans[1])]) == 1
    assert "条項の判定行の過不足" in capsys.readouterr().err
    result = pathlib.Path(original)
    result.write_text(
        result.read_text(encoding="utf-8") + "条項1: 達成 — 根拠: 根拠1\n条項2: 未達 — 根拠: 根拠2\n",
        encoding="utf-8",
    )
    assert check_exec_review_return.main([*args, "--plan", str(plans[0])]) == 1
    assert "指摘管理表" in capsys.readouterr().err
    assert check_exec_review_return.main([*args, "--plan", str(plans[0]), "--plan", str(plans[1])]) == 0


def test_requires_condition_rows_from_the_selected_wi_version(tmp_path, capsys):

    name = "20261210-180500-001.md"
    saved = tmp_path / name
    saved.write_text(
        "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n",
        encoding="utf-8",
    )
    originals = tmp_path / "originals.json"
    originals.write_text(json.dumps({name: str(saved)}), encoding="utf-8")
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        f"| {name} | R1 | 主要完成状態 | 対象 | 反映内容1 |\n| {name} | 1 | 補足条件 | 確認 | 完成条件1 |\n",
        encoding="utf-8",
    )
    original = pathlib.Path(_original(tmp_path, "該当文書なし（git grep 終了1）"))
    args = [
        str(original),
        "--cwd",
        str(tmp_path),
        "--review-contract",
        str(contract),
        "--originals",
        str(originals),
        "--review-basis",
        "WI",
        "--wi-record",
        name,
    ]
    assert check_exec_review_return.main(args) == 1
    assert "不足" in capsys.readouterr().err
    body = original.read_text(encoding="utf-8")
    verdicts = f"{name} 完成条件R1: 達成 — 根拠: 対象\n{name} 完成条件1: 未達 — 根拠: 確認の不足\n"
    original.write_text(body + verdicts, encoding="utf-8")
    assert check_exec_review_return.main(args) == 0
    original.write_text(body + verdicts + verdicts, encoding="utf-8")
    assert check_exec_review_return.main(args) == 1
    assert "重複" in capsys.readouterr().err

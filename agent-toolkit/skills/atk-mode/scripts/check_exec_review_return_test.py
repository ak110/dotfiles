import json
import pathlib

import check_exec_review_return
import pytest
from agent_toolkit._atk.managed_temp.creation import resolve_session_temp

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


@pytest.mark.parametrize(
    "arguments",
    [["--wi-record", "a.md b.md"], ["--wi-record", "a.md", "--wi-record", "b.md"]],
    ids=["one-value", "repeated"],
)
def test_every_wi_record_value_reaches_the_check(tmp_path, monkeypatch, arguments):
    """`WI記録`の複数のWIは、1つの値に並べても反復で渡しても全てが照合に使われる。  pyfltr: allow-comment"""
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(check_exec_review_return, "exec_review_reason", lambda _text, *, cwd, inputs: seen.append(inputs))
    original = tmp_path / "return.md"
    original.write_text("状態: completed\n", encoding="utf-8")

    assert check_exec_review_return.main([str(original), "--cwd", str(tmp_path), *arguments]) == 0

    assert seen[0]["WI記録"].split() == ["a.md", "b.md"]


@pytest.mark.parametrize("defect", ["none", "verdict", "contract"])
@pytest.mark.parametrize("basis", ["計画", "計画、WI"])
def test_partial_integration_checks_only_the_integrated_wis(tmp_path, capsys, basis, defect):
    """計画の関連WIが6件で`WI記録`が2件の部分統合では、2件の条件行だけを全て照合する。  pyfltr: allow-comment"""
    names = [f"20261210-180500-00{index}.md" for index in range(1, 7)]
    integrated = names[:2]
    originals = {}
    for name in names:
        saved = tmp_path / name
        saved.write_text(
            "---\ntype: awi\nsource: fixture\n---\n# 原本\n## 反映内容と反映先\n- 対象\n## 完成条件\n- 確認\n",
            encoding="utf-8",
        )
        originals[name] = str(saved)
    manifest = tmp_path / "originals.json"
    manifest.write_text(json.dumps(originals), encoding="utf-8")
    plan = tmp_path / "plan.md"
    plan.write_text(
        f"---\nlaunch_route: implement\ntarget_repo: {tmp_path}\nrelated_wis:\n"
        + "".join(f"  - {name}\n" for name in names)
        + "---\n\n# 計画\n",
        encoding="utf-8",
    )
    plan.with_suffix(".exec-review.tsv").touch()
    contracted = integrated[:1] if defect == "contract" else integrated
    contract = tmp_path / "contract.md"
    contract.write_text(
        "| WI | 条件番号 | 区分 | 内容 | 出典 |\n| --- | --- | --- | --- | --- |\n"
        + "".join(
            f"| {name} | R1 | 主要完成状態 | 対象 | 反映内容1 |\n| {name} | 1 | 補足条件 | 確認 | 完成条件1 |\n"
            for name in contracted
        ),
        encoding="utf-8",
    )
    original = pathlib.Path(_original(tmp_path, "該当文書なし（git grep 終了1）"))
    judged = integrated[:1] if defect == "verdict" else integrated
    original.write_text(
        original.read_text(encoding="utf-8")
        + "".join(f"{name} 完成条件R1: 達成 — 根拠: 対象\n{name} 完成条件1: 達成 — 根拠: 確認\n" for name in judged),
        encoding="utf-8",
    )
    args = [
        str(original),
        "--cwd",
        str(tmp_path),
        "--plan",
        str(plan),
        "--review-contract",
        str(contract),
        "--originals",
        str(manifest),
        "--review-basis",
        basis,
        "--wi-record",
        "、".join(integrated),
    ]
    if defect == "none":
        assert check_exec_review_return.main(args) == 0
        assert "合格" in capsys.readouterr().out
        return
    assert check_exec_review_return.main(args) == 1
    error = capsys.readouterr().err
    assert integrated[1] in error
    assert not any(name in error for name in names[2:])


def test_save_rejects_the_verification_original_as_draft(tmp_path, capsys):
    original = tmp_path / "verification.md"
    original.write_bytes(b"verification")
    assert check_exec_review_return.main([str(original), "--save", "--verification-original", str(original)]) == 2
    assert "検証原本" in capsys.readouterr().err
    assert original.read_bytes() == b"verification"


def test_each_round_saves_a_new_original_and_preserves_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "review-return-isolated")
    own_dir = resolve_session_temp("review-return-isolated")
    record = tmp_path / "scan.md"
    record.write_text("git grep -l 観点 終了コード1\n", encoding="utf-8")
    draft = _original(tmp_path, f"確認済み（{record}）")
    evidence = [tmp_path / f"evidence-{index}.md" for index in range(3)]
    for path in evidence:
        path.write_bytes(path.name.encode())
    saved = []
    for index, originals in enumerate((evidence[:1], evidence[1:], evidence[-1:]), start=1):
        args = [draft, "--save", "--cwd", str(tmp_path), "--start-head", _START, "--round", str(index)]
        for original in originals:
            args.extend(("--verification-original", str(original)))
        assert check_exec_review_return.main(args) == 0
        output = capsys.readouterr().out.splitlines()
        path = pathlib.Path(output[1].removeprefix("正式原本: "))
        assert path.is_relative_to(own_dir)
        saved.append(path)
    assert len(set(saved)) == 3
    assert all(path.read_bytes() == pathlib.Path(draft).read_bytes() for path in saved)
    assert all(path.read_bytes() == path.name.encode() for path in evidence)
    for key in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"):
        monkeypatch.delenv(key, raising=False)
    assert check_exec_review_return.main([draft, "--save", "--cwd", str(tmp_path), "--start-head", _START]) == 2
    assert all(path.read_bytes() == pathlib.Path(draft).read_bytes() for path in saved)


def test_save_does_not_accept_an_output_path(tmp_path):
    original = tmp_path / "evidence.md"
    original.write_bytes(b"verification")
    with pytest.raises(SystemExit, match="2"):
        check_exec_review_return.main(["draft.md", str(original), "--save"])
    assert original.read_bytes() == b"verification"


def test_save_writes_fixed_target_lists_next_to_new_original(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "fixed-review-isolated")
    record = tmp_path / "scan.md"
    record.write_text("git grep -l 観点 終了コード1\n", encoding="utf-8")
    draft = pathlib.Path(_original(tmp_path, f"確認済み（{record}）"))
    inputs = []
    for i in range(2):
        item = tmp_path / f"input-{i}" / "targets.txt"
        item.parent.mkdir()
        item.write_bytes(f"対象{i}\n".encode())
        inputs.append(item)
    prefix = draft.read_text(encoding="utf-8")
    proof = [f"20261212-000000-00{i + 1}.md 固定対象証拠: " for i in range(2)]
    draft.write_text(prefix + "".join(f"{p}{source}\n" for p, source in zip(proof, inputs, strict=True)), encoding="utf-8")
    assert check_exec_review_return.main([str(draft), "--save", "--cwd", str(tmp_path), "--start-head", _START]) == 0
    saved = pathlib.Path(capsys.readouterr().out.splitlines()[1].removeprefix("正式原本: "))
    for line, p, source in zip(saved.read_text(encoding="utf-8").splitlines()[-2:], proof, inputs, strict=True):
        copy = pathlib.Path(line.removeprefix(p))
        assert copy.parent == saved.parent and copy != source
        assert copy.read_bytes() == source.read_bytes()
        assert f"{p}{source}" in draft.read_text(encoding="utf-8")


def test_failed_fixed_target_save_does_not_suggest_returning_the_body(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "failed-fixed-review-isolated")
    record = tmp_path / "scan.md"
    record.write_text("git grep -l 観点 終了コード1\n", encoding="utf-8")
    draft = pathlib.Path(_original(tmp_path, f"確認済み（{record}）"))
    body = draft.read_text(encoding="utf-8") + f"20261212-000000-001.md 固定対象証拠: {tmp_path / 'missing.txt'}\n"
    draft.write_text(body, encoding="utf-8")
    assert check_exec_review_return.main([str(draft), "--save", "--cwd", str(tmp_path), "--start-head", _START]) == 2
    captured = capsys.readouterr()
    assert "正式原本:" not in captured.out
    assert "不足と再開条件" in captured.err and "本文で返す" not in captured.err
    assert draft.read_text(encoding="utf-8") == body

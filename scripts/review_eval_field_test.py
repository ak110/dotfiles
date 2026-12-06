import json
import pathlib

import pytest
import review_eval

_EXPECT = {"id": "removal", "description": "比較の不足", "field": "削れる部分", "patterns": ["無く", "比較していない"]}


@pytest.mark.parametrize(
    ("removable", "detected"),
    [("リースを無くす案は比較していない。", ["removal"]), ("無くす案と比較している。削れるものは無い。", [])],
)
def test_draft_review_expectation_with_field_matches_that_field(tmp_path, monkeypatch, capsys, removable, detected) -> None:
    cases = tmp_path / "cases.json"
    case = {
        "id": "draft",
        "kind": "見逃し",
        "role": "wi-draft-review",
        "repo": "target",
        "plan": "plans/2026/10/01-0000_case",
        "revision": "0" * 40,
        "description": "欄の照合",
        "expect": {"detect": [_EXPECT], "absent": []},
    }
    cases.write_text(json.dumps({"cases": [case]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    result = tmp_path / "result.md"
    result.write_text(
        "判定: 修正要\n確認段階: 方針\n対象資料: /plan.md\n未解決指摘: 1\n指摘:\n- リースを無くす案は比較していない\n"
        f"確認した要求と根拠: 原要求\n削れる部分: {removable}\n",
        encoding="utf-8",
    )
    assert review_eval.main(["score", "--result", f"draft={result}"]) == 0
    scored = json.loads(capsys.readouterr().out.splitlines()[0])
    assert scored["detected"] == detected
    assert scored["unclassified"] == [{"row": 1, "location": str(pathlib.Path(result))}]


@pytest.mark.parametrize("removable", [None, ""])
def test_missing_or_empty_named_field_fails_scoring(tmp_path, monkeypatch, capsys, removable) -> None:
    cases = tmp_path / "cases.json"
    case = {
        "id": "control",
        "kind": "正常対照",
        "role": "wi-draft-review",
        "repo": "target",
        "plan": "plans/2026/10/01-0000_case",
        "revision": "0" * 40,
        "description": "欄の欠落",
        "expect": {"detect": [], "absent": [_EXPECT]},
    }
    cases.write_text(json.dumps({"cases": [case]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(review_eval, "CASES_PATH", cases)
    result = tmp_path / "result.md"
    field = "" if removable is None else f"削れる部分: {removable}\n"
    result.write_text(
        "判定: 合格\n確認段階: 方針\n対象資料: /plan.md\n未解決指摘: 0\n指摘:\n- なし\n確認した要求と根拠: 原要求\n" + field,
        encoding="utf-8",
    )
    assert review_eval.main(["score", "--result", f"control={result}"]) == 1
    assert "削れる部分" in capsys.readouterr().err
    assert not result.with_suffix(".score.json").exists()

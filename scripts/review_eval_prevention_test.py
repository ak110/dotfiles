import json
import pathlib

import pytest
import review_eval_prevention as evaluation


def test_samples_have_known_verdicts() -> None:
    _, samples = evaluation.load_samples()
    assert len({sample.wi for sample in samples.values()}) == len(samples)
    assert {sample.verdict for sample in samples.values()} == set(evaluation.VERDICTS)


@pytest.mark.parametrize("heading", ["## 原因分析\n\n", ""])
def test_writer_does_not_see_the_original_prevention(heading: str) -> None:
    text = (
        f"---\nkind: bug\n---\n\n# 題名\n\n{heading}- 原因: 取り違え\n- **再発防止**: 元の策\n  続き\n"
        "- 再発: 範囲不足\n- 確認: 直った\n\n## 完成条件\n\n- 別の節\n"
    )
    written = evaluation.section("S01", text, with_prevention=False)
    assert "原因: 取り違え" in written
    assert "確認: 直った" in written
    assert not {"元の策", "続き", "範囲不足", "別の節"} & set(written.replace("\n", " ").split())
    assert "元の策" not in written


def test_mixed_rows_hide_the_format_and_are_scored_per_side(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "write-input.md").write_text("## S01\n\n# 甲\n\n## S100\n\n# 乙\n", encoding="utf-8")
    (tmp_path / "before.tsv").write_text("S01\t再発防止: 直した\nS100\t再発防止: 試験を足した\n", encoding="utf-8")
    (tmp_path / "after.tsv").write_text("S01\t再発防止: 別の例 → 共通化\nS100\t再発防止: 他の例 → 検査\n", encoding="utf-8")
    arguments = ["--before", str(tmp_path / "before.tsv"), "--after", str(tmp_path / "after.tsv"), "--out", str(tmp_path)]
    assert evaluation.main(["mix", *arguments]) == 0
    given = (tmp_path / "judge-input.md").read_text(encoding="utf-8")
    assert all(text in given for text in ("直した", "試験を足した", "共通化", "検査"))
    assert "例" not in given
    key = json.loads((tmp_path / "key.json").read_text(encoding="utf-8"))
    verdicts = tmp_path / "verdicts.tsv"
    verdicts.write_text(
        "".join(f"{number}\t{'防止' if row['side'] == 'after' else '言い換え'}\t理由\n" for number, row in key.items()),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert evaluation.main(["score", "--key", str(tmp_path / "key.json"), "--verdicts", str(verdicts)]) == 0
    counted = json.loads(capsys.readouterr().out)
    assert (counted["before"]["言い換え"], counted["after"]["防止"]) == (2, 2)


def test_score_rejects_missing_rows() -> None:
    with pytest.raises(ValueError, match="R01"):
        evaluation.score({"R01": {"side": "after", "sample": "S01", "text": ""}}, {})


def test_duplicate_label_is_rejected(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "rows.tsv"
    path.write_text("S01\t甲\nS01\t乙\n", encoding="utf-8")
    with pytest.raises(ValueError, match="S01"):
        evaluation.read_rows(path)

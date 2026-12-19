"""「前回から残存」の指摘連鎖が複数ラウンドの自由形式応答・再確認で整合することを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import review_table as table
from agent_toolkit._testing.review_table_support import _TRACK, _isolated_home

__all__ = ["_isolated_home"]


@pytest.mark.parametrize("round_value", [2, 3, 4])
def test_carried_rows_chain_across_rounds_without_ceremony_labels(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], round_value: int
) -> None:
    path = tmp_path / "plan.exec-review.tsv"
    table.add(path, "1", _TRACK, "docs/ops.md:1", "指摘1", "仕様")
    table.respond(path, "", "", "", "", "初回修正", "", row_id=1)
    current_row = 1
    for r in range(2, round_value + 1):
        table.recheck(path, current_row, str(r), "未対応", f"ラウンド{r}で残る問題")
        current_row = len(table.read_rows(path))
        table.respond(path, "", "", "", "", f"ラウンド{r}の修正", "", row_id=current_row)
    capsys.readouterr()
    with pytest.raises(SystemExit) as returned:
        atk.main(["review-table", "validate", str(path), "--for-repair"], home=tmp_path)
    assert returned.value.code == 0
    assert table.validate(path) == 0

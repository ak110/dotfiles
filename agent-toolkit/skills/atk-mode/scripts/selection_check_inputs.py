from __future__ import annotations

from collections.abc import Collection
from typing import NamedTuple


class Check(NamedTuple):
    key: str
    label: str
    reads: tuple[str, ...]


# 書式不良は読める項目の値を無効にしない。各欄を親の型と分けて指定する。  # pyfltr: allow-comment
CHECK_INPUTS = (
    Check("unknown-section", "判断入力の許可欄", ("判断入力の写像",)),
    Check("selection-shape", "選定の型", ("判断入力の写像",)),
    Check("order-shape", "レーン順序の型", ("判断入力の写像",)),
    Check("waiting-shape", "公開待ちの型", ("判断入力の写像",)),
    Check("candidate-uniqueness", "候補名の重複", ("候補原本のWI名",)),
    Check("waiting-first", "公開待ちの各行", ("公開待ちの写像",)),
    Check("waiting-second", "公開待ちの依存先", ("公開待ちの写像", "候補原本の依存")),
    Check("wi-row", "選定行の型", ("選定の列",)),
    Check("wi-name", "WI名の型と重複", ("選定の行",)),
    Check("wi-assignment", "レーン割当の型", ("選定の行",)),
    Check("wi-freshness", "手書きの鮮度", ("選定の行",)),
    Check("wi-unknown", "選定行の許可欄", ("選定の行",)),
    Check("wi-metadata", "選定行の任意欄", ("選定の行",)),
    Check("wi-scope", "候補範囲と既存割当", ("WI名", "候補原本と公開待ち")),
    Check("urgent-facts", "優先着手の根拠", ("候補原本と公開待ち",)),
    Check("order-row", "順序行の型", ("レーン順序の列",)),
    Check("order-unknown", "順序行の許可欄", ("レーン順序の行",)),
    Check("order-lane", "順序行のレーンの型と重複", ("レーン順序の行",)),
    Check("order-deps", "開始依存の型と重複", ("レーン順序の行",)),
    Check("order-self", "自己依存", ("順序行のレーン", "開始依存の文字列列")),
    Check("order-assignment", "順序行と割当の対応", ("順序行のレーン", "割当レーン")),
    Check("order-missing", "開始依存の存在", ("開始依存の文字列列", "既存・追加・移管元のレーン")),
    Check("wi-prerequisites", "先行WIとの割当・順序", ("候補原本と公開待ち", "WI名と割当")),
    Check("wi-urgent", "優先着手の順序", ("候補原本と公開待ち", "WI名と割当", "優先着手できない理由")),
    Check("wi-bound", "レーン上限", ("候補原本と公開待ち", "WI名と割当")),
    Check("wi-coverage", "割当の不足", ("候補原本と公開待ち", "WI名と割当")),
    Check("order-graph", "開始依存の循環・移管順", ("レーンの割当と状態・移管元", "開始依存の列と順序行のレーン")),
)


def skipped_checks(keys: Collection[str], unavailable: Collection[str], *, label: str = "") -> str:
    names = "・".join(check.label for check in CHECK_INPUTS if check.key in keys)
    prefix = f"{label}: " if label else ""
    return f"{prefix}検査を省略（{names}）: {'・'.join(unavailable)}を読めない"

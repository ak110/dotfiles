from __future__ import annotations

import pytest

from agent_toolkit._common.runtime_inserted import reported_improvement_lines


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("完了\n気付いた改善点: 遅い\n- 対象はCI\n  続き\n\n- 結果\n\n別の段落\n- C", ["遅い - 対象はCI 続き - 結果"]),
        ("- 気付いた改善点: 遅い\n  - 対象\n- 根拠: C", ["遅い - 対象"]),
        ("気付いた改善点: A\n- 対象\n- 気付いた改善点: B\n- 根拠", ["A - 対象", "B"]),
        ("気付いた改善点: A\n- ~~~md\n  - 例\n  ~~~\n- 対象\n- 振り返り候補: C", ["A - 対象"]),
        ("気付いた改善点: A\n- ```x```が遅い\n- 対象", ["A - ```x```が遅い - 対象"]),
        ("気付いた改善点: なし\n- 補足", []),
        ("- 気付いた改善点: 遅い", ["遅い"]),
        ("気付いた改善点:\n- A\n- B\n\n- C\n\n## 次\n- D", ["A", "B", "C"]),
        ("気付いた改善点:\n\n1. A\n2) B\n待機中: x", ["A", "B"]),
        ("気付いた改善点:\n- A\n  続き\n  - 下の階層\n\n  次の段落\n- B\n\n別の段落\n- C", ["A 続き - 下の階層 次の段落", "B"]),
        ("気付いた改善点:\n  - A\n- B", ["A", "B"]),
        ("- 気付いた改善点:\n  - A\n  - B\n- 根拠: C", ["A", "B"]),
        ("気付いた改善点:\n- 気付いた改善点: A\n気付いた改善点: B", ["A", "B"]),
        ("気付いた改善点:\n遅い\n対象はCI", []),
        ("気付いた改善点:\n\n待機中: a2-y", []),
        ("気付いた改善点:\n\n状態: completed\n- 結果", []),
        ("気付いた改善点:\n- A\n```text\n- 例\n```\n- B", ["A", "B"]),
        ("```text\n気付いた改善点:\n- 例\n```\n> 気付いた改善点: 引用\n    気付いた改善点: 字下げ", []),
        ('<atk-auto source="test" kind="notice">\n気付いた改善点: 内部\n</atk-auto>', []),
        ("気付いた改善点:", []),
        ("気付いた改善点:\n\n## 次", []),
        *(
            (f"気付いた改善点:{separator}{body}", [])
            for separator in (" ", "\n- ")
            for body in ("なし", "なし。", "特になし。", "特にありません。", "なし（変更は行っていない）。", "なし。（補足）")
        ),
        *((f"気付いた改善点: {body}", [body]) for body in ("なしで起動すると失敗する", "なし。ただし検査が遅い")),
    ],
)
def test_reported_improvements_are_returned_per_item(text: str, expected: list[str]) -> None:
    assert reported_improvement_lines(text) == [f"気付いた改善点: {body}" for body in expected]

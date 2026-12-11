import pathlib

import pytest

from agent_toolkit._agents_server.draft_review_responses import require_draft_responses
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.parametrize(
    "text",
    [
        "### 指摘1\n- 扱い: 修正済み\n- 検収結果: 3節で全分岐を確かめた\n### 指摘2\n扱い: 不採用\n根拠: 原要求に無い\n",
        "扱い：解釈相違（範囲）\n根拠： 逐語引用の対象は画面だけ\n",
    ],
    ids=["fixed-and-rejected", "fullwidth-colon"],
)
def test_complete_responses_are_accepted(tmp_path: pathlib.Path, text: str) -> None:
    path = tmp_path / "responses.md"
    path.write_text(text, encoding="utf-8")

    require_draft_responses(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("修正の説明だけ\n", "`扱い:`の行がありません"),
        ("扱い: 修正済み\n直した箇所: 2節\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果: 済\n扱い: 不採用\n", "2件目（不採用）に根拠が無い"),
        ("扱い: 修正済み\n検収結果:\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 対応した\n検収結果: 済\n", "1件目の扱いが"),
    ],
    ids=["no-disposition", "fixed-without-result", "rejected-without-reason", "empty-result", "unknown-disposition"],
)
def test_missing_fields_are_rejected_before_delivery(tmp_path: pathlib.Path, text: str, message: str) -> None:
    path = tmp_path / "responses.md"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ActionableError, match="再判定は未配送") as raised:
        require_draft_responses(path)

    assert message in raised.value.reason

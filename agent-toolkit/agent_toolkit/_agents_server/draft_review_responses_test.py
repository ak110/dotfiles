import pathlib

import pytest

from agent_toolkit._agents_server.draft_review_responses import require_draft_responses
from agent_toolkit._common.next_action import ActionableError


@pytest.mark.parametrize(
    "text",
    [
        "### 指摘1\n- 扱い: 修正済み\n- 検収結果: 3節で全分岐を確かめた\n### 指摘2\n扱い: 不採用\n根拠: 原要求に無い\n",
        "扱い：解釈相違（範囲）\n根拠： 逐語引用の対象は画面だけ\n",
        "扱い: 修正済み\n検収結果: 3節で全分岐を確かめた\n- 起動時と再開時に到達可\n"
        "扱い: 不採用\n根拠: 原要求に無い\n- 対象を原文の2段落目に照合\n",
        "前回指摘: なし\n差分と直接の影響範囲: 2節の例と、その例を参照する3節を更新\n",
        "前回指摘: なし（差分なし）\n",
        "前回指摘: 6件\n扱い: 修正済み\n検収結果: 6件を照合した\n",
        "前回指摘: 返却 D:/review/result.md\n扱い: 不採用\n根拠: 原要求の対象外\n",
        "要求識別子: A\n前回指摘: なし\n差分と直接の影響範囲: 例を更新\n"
        "要求識別子: B\n### 指摘1\n扱い: 修正済み\n検収結果: 起動と再開を確認\n",
    ],
    ids=[
        "fixed-and-rejected",
        "fullwidth-colon",
        "same-line-values-with-details",
        "no-findings",
        "no-findings-with-note",
        "findings-count",
        "findings-location",
        "mixed-requests",
    ],
)
def test_complete_responses_are_accepted(tmp_path: pathlib.Path, text: str) -> None:
    path = tmp_path / "responses.md"
    path.write_text(text, encoding="utf-8")

    require_draft_responses(path)


@pytest.mark.parametrize(
    "text",
    [
        "### 指摘1\n扱い: 修正済み\n検収結果: 起動を確認\n### 指摘2\n",
        "### 指摘1\n扱い: 修正済み\n検収結果: 指摘2の停止を確認\n### 指摘2\n",
    ],
    ids=["missing-second-response", "second-result-under-first"],
)
def test_delivery_does_not_certify_correspondence_with_previous_findings(tmp_path: pathlib.Path, text: str) -> None:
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
        ("扱い: 修正済み\n検収結果:  \n- 起動と再開を確認\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n照合結果: 前稿との比較で削除なし\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n- 照合結果: 前稿との比較で削除なし\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n照合結果\n========\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n### 指摘2\n扱い: 不採用\n根拠: 範囲外\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n### 指摘2\n検収結果: 別の結果\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n根拠: 別の欄\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 不採用\n根拠:\n- \n", "1件目（不採用）に根拠が無い"),
        ("扱い: 不採用\n根拠:\n原要求に無い\n", "1件目（不採用）に根拠が無い"),
        ("扱い:\n検収結果: 済\n", "1件目の扱いが"),
        ("扱い:\n修正済み\n検収結果: 済\n", "1件目の扱いが"),
        ("扱い: 対応した\n検収結果: 済\n", "1件目の扱いが"),
        ("前回指摘:\n", "値は欄名と同じ行"),
        ("前回指摘:\nなし\n", "値は欄名と同じ行"),
        ("前回指摘: なし（差分なし）\n扱い: 修正済み\n検収結果: 済\n", "`扱い:`と併用できません"),
        ("前回指摘: なし\n前回指摘: なし（差分なし）\n", "0件の申告は1回"),
        ("前回指摘: 6件\n", "`扱い:`の行がありません"),
        ("前回指摘: 6件\n扱い: 修正済み\n", "1件目（修正済み）に検収結果が無い"),
        ("前回指摘:\n扱い: 不採用\n根拠: 範囲外\n", "値は欄名と同じ行"),
        ("要求識別子:\nA\n前回指摘: なし\n", "`要求識別子:`の値が空欄"),
        ("前回指摘: なし\n扱い: 修正済み\n検収結果: 済\n", "`前回指摘: なし`は"),
        (
            "要求識別子: A\n扱い: 修正済み\n検収結果:\n要求識別子: B\n扱い: 修正済み\n検収結果: Bの結果\n",
            "要求識別子 A: 1件目（修正済み）に検収結果が無い",
        ),
        (
            "要求識別子: A\n扱い: 修正済み\n要求識別子: B\n検収結果: Bの結果\n扱い: 不採用\n根拠: 範囲外\n",
            "要求識別子 A: 1件目（修正済み）に検収結果が無い",
        ),
        ("扱い: 修正済み\n検収結果:\n-\n", "1件目（修正済み）に検収結果が無い"),
        ("扱い: 修正済み\n検収結果:\n1.\n", "1件目（修正済み）に検収結果が無い"),
        (
            "要求識別子: A\n前回指摘: なし\n扱い: 修正済み\n検収結果: 済\n要求識別子: B\n前回指摘: なし\n",
            "要求識別子 A: `前回指摘: なし`は",
        ),
    ],
    ids=[
        "no-disposition",
        "fixed-without-result",
        "rejected-without-reason",
        "empty-result",
        "next-line-detail-is-not-result",
        "reconciliation-is-not-result",
        "bulleted-reconciliation-is-not-result",
        "setext-heading-is-not-result",
        "heading-is-not-result",
        "later-result-does-not-fill-empty-field",
        "next-field-is-not-result",
        "empty-reason-bullet",
        "next-line-is-not-reason",
        "empty-disposition",
        "next-line-is-not-disposition",
        "unknown-disposition",
        "empty-no-findings",
        "next-line-is-not-no-findings",
        "annotated-no-findings-conflicts-with-disposition",
        "repeated-no-findings",
        "count-without-disposition",
        "count-does-not-excuse-missing-result",
        "empty-previous-findings-with-disposition",
        "next-line-is-not-request-id",
        "mixed-no-findings-and-disposition",
        "next-request-is-not-result",
        "result-cannot-cross-requests",
        "empty-bullet-without-spaces",
        "empty-ordered-bullet",
        "contradictory-single-request",
    ],
)
def test_missing_fields_are_rejected_before_delivery(tmp_path: pathlib.Path, text: str, message: str) -> None:
    path = tmp_path / "responses.md"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ActionableError, match="再判定は未配送") as raised:
        require_draft_responses(path)

    assert message in raised.value.reason

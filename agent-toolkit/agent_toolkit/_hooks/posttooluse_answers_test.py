"""posttooluse_answersの契約テスト。"""

import json
import pathlib

import pytest

from agent_toolkit._testing.posttooluse_support import _ask_user_question_payload, _run

_FREE_TEXT = "process-loopが動いてるからそっちでマージされるはず"


_QUESTION = "Issue対応の回までマージを待ちますか？"


_MULTI_QUESTION = "どの対応を進めますか？"


_LABELS = ("待つ (Recommended)", "今すぐマージする")


@pytest.mark.parametrize(
    "tool_response",
    [
        pytest.param({}, id="labels-only"),
        pytest.param({"answers": {_QUESTION: _FREE_TEXT}, "afkTimeoutMs": 60000}, id="afk-timeout"),
        pytest.param(
            {"answers": {_QUESTION: "(notes only)"}, "annotations": {_QUESTION: {"preview": "案"}}}, id="preview-only"
        ),
    ],
)
def test_answer_without_user_text_receives_no_notice(tmp_path: pathlib.Path, tool_response: dict) -> None:
    result = _run(_ask_user_question_payload("ask-user-question-labels", tool_response), state_dir=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


# test-copy-contract: 回答欄4種から抽出した本文の例示・調査・引用に応じて通知を選択し、感嘆符では通知しない契約。
@pytest.mark.parametrize("field", ["response", "answers", "annotations", "multi"])
@pytest.mark.parametrize(
    "text",
    [
        "違います！！",
        "https://example.org/\n例えば設定を改善できる？",
        "例えば設定などを調査して",
        "例えば設定, 調査して",
        "`例えば調査`は引用です",
        "全体が分かりにくい。例えば表示順を簡潔にすべき",
    ],
)
def test_free_text_content_notices_match_prompt(tmp_path: pathlib.Path, field: str, text: str) -> None:
    responses: dict[str, dict[str, object]] = {
        "response": {"response": text},
        "answers": {"answers": {_QUESTION: text}},
        "annotations": {"annotations": {_QUESTION: {"notes": text}}},
        "multi": {"answers": {_MULTI_QUESTION: f"{_LABELS[0]}, {text}"}},
    }
    response = responses[field]
    result = _run(_ask_user_question_payload("content-notices", response), state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "事実の主張か是正を求める対象を含む場合がある" not in context
    assert "この注記は`AskUserQuestion`" not in context
    assert "interpret-user-input/references/resolve-user-input.md" in context
    assert "`agent-toolkit:confirm-with-user`「手段の選択」" in context
    if text.startswith("https://"):
        assert "URL（1行目）" in context
    has_example = not text.startswith("`") and "例えば" in text
    assert ("「原文の保持と取り込み」" in context) == has_example


# test-copy-contract: 同じ案内の再送を抑え、例示の文が変わったときだけ新しい文を案内する契約。
@pytest.mark.parametrize("changed_field", ["tool_use_id", "question", "answer"])
def test_free_text_guidance_is_not_repeated_for_new_answers(tmp_path: pathlib.Path, changed_field: str) -> None:
    payload = _ask_user_question_payload("free-text-notice-target", {"response": "例えば設定を調査して！！"})
    payload["tool_use_id"] = "question-call-1"
    payload["tool_input"] = {"questions": payload["tool_response"]["questions"]}

    def context(event: dict) -> str:
        result = _run(event, state_dir=tmp_path)
        assert result.returncode == 0, result.stderr
        if not result.stdout:
            return ""
        return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]

    first = context(payload)
    for marker in ("自由記述の回答", "例の外にも対象があるか"):
        assert marker in first
    assert not context(payload)

    changed = json.loads(json.dumps(payload))
    if changed_field == "tool_use_id":
        changed["tool_use_id"] = "question-call-2"
    elif changed_field == "question":
        question = "別の対応について回答しますか？"
        changed["tool_input"]["questions"][0]["question"] = question
        changed["tool_response"]["questions"][0]["question"] = question
        changed["tool_response"]["answers"][question] = changed["tool_response"]["answers"].pop(_QUESTION)
    else:
        changed["tool_response"]["response"] = "例えば実装を調査して！！"
    updated = context(changed)
    if changed_field == "answer":
        assert "例えば実装を調査して！！" in updated
        assert "自由記述の回答" not in updated
    else:
        assert not updated
    assert not context(changed)


@pytest.mark.parametrize(
    ("answer", "free_text"),
    [("A, B, C", False), ("A, C", False), ("C, A, B", False), ("A, B, 例えば設定も", True), ("A, B, C, 自由記述, 続き", True)],
)
def test_multi_select_label_containing_separator_is_not_free_text(
    tmp_path: pathlib.Path, answer: str, *, free_text: bool
) -> None:
    response = {
        "questions": [
            {"question": _MULTI_QUESTION, "multiSelect": True, "options": [{"label": label} for label in ("A", "A, B", "C")]}
        ],
        "answers": {_MULTI_QUESTION: answer},
    }
    result = _run(_ask_user_question_payload("label-with-separator", response), state_dir=tmp_path)
    assert ("自由記述の回答" in result.stdout) is free_text

"""agent-toolkit/agent_toolkit/_common/response_language_check.py のテスト。"""

import json

import pytest

from agent_toolkit._common.response_language_check import (
    CheckOutcome,
    check_text,
)

def _make_mixed(japanese_count: int, english_word_count: int) -> str:
    japanese = "あ" * japanese_count
    words = " ".join(["word"] * english_word_count)
    if japanese and words:
        return japanese + " " + words
    return japanese or words


_ENGLISH_DISCOURSE_MARKERS = [
    "Now、調査を続ける。",
    "Next 実装単位へ進む。",
    "Then: 検証結果を確認する。",
    "First 対象ファイルを読む。",
    "Also、既存テストを維持する。",
    "Finally、コミットする。",
    "Let's 実装へ着手する。",
    "Let me 実装へ着手する。",
    "So、方針を確定する。",
    "Okay、方針を確定する。",
    "now、小文字表記でも検出する。",
]

_FIXED_RETURN_VALUES = [
    "AUTO_RESUME_COMPLETED",
    "EXPLORE_FIRST_CONTENT",
    "Foo_Bar_Baz",
    "auto-resume-completed",
    "--no-fix --dry-run",
    "README.md CHANGELOG.md",
    "foo.bar.baz",
    "RESULT: PASS",
]

_PATH_LIKE_IDENTIFIERS = [
    "/opt/project/agent-toolkit/hooks.py",
    "agent-toolkit/agent_toolkit/_hooks/stop_session.py",
    "C:\\Users\\aki\\dotfiles\\hook.py",
    "550e8400-e29b-41d4-a716-446655440000",
    "b4acde0123456789abcdef0123456789abcdef01",
    "pending_observation",
    "RESULT2: PASS3",
    "AUTO_RESUME_COMPLETED.",
]


@pytest.mark.parametrize("fenced", [False, True])
def test_review_return_explanation_is_not_hidden_by_json(fenced: bool):
    text = json.dumps(
        [
            {
                "retain": (
                    "reviewer/reviewee 기준의 소유 위치, review-table 8열 TSV, "
                    "file経由の入出力、対象成果物作成規範の読込順。"
                )
            }
        ],
        ensure_ascii=False,
    )
    if fenced:
        text = "```json\n" + text + "\n```"
    assert check_text(text)[0] is CheckOutcome.WARN
    corrected = text.replace("기준의 소유 위치", "基準の所有位置").replace("8열", "8列")
    assert check_text(corrected)[0] is not CheckOutcome.WARN

@pytest.mark.parametrize(
    "text",
    [
        "引用:「기준의 소유 위치」を日本語へ翻訳する。",
        "> 기준의 소유 위치\n入力を確認した。",
        "```text\n기준의 소유 위치\n```\n原文を保存した。",
        '{"input":"기준의 소유 위치", "analysis":"内部資料"}',
        "`기준의`は原文の識別子である。",
    ],
)
def test_foreign_material_is_preserved(text: str):
    assert check_text(text)[0] is not CheckOutcome.WARN


@pytest.mark.parametrize(
    "text",
    [
        "```text\nDone here.\n```",
        "`Done here.`",
        "https://example.com/done",
    ],
)
def test_excludes_code_and_url_from_language_check(text: str):
    outcome, body = check_text(text)
    assert outcome is CheckOutcome.SKIP
    assert body is None


@pytest.mark.parametrize("identifier", [*_PATH_LIKE_IDENTIFIERS, *_FIXED_RETURN_VALUES])
def test_excludes_bare_machine_identifiers_from_word_ratio(identifier: str) -> None:
    outcome, body = check_text("確認: " + " ".join([identifier] * 8))
    assert outcome is not CheckOutcome.WARN
    assert body is None


@pytest.mark.parametrize("text", _FIXED_RETURN_VALUES)
def test_fixed_return_values_are_not_english_prose(text: str) -> None:
    assert check_text(text)[0] is not CheckOutcome.WARN


@pytest.mark.parametrize(
    "text",
    [
        "status: checkpoint\ntype: review_round\nround: 2\nfindings_count: 3\nrequirement_spec_count: 0",
        "status: checkpoint\ntype: merge_request",
        (
            "統合完了\n"
            "merged_head: 0123456789abcdef0123456789abcdef01234567\n"
            'deferred_adopt_commits: [{"awi":"20260101-ccc.md","commit":"0123456789abcdef0123456789abcdef01234567"}]\n'
            "adopted: 20260101-aaa.md, 20260101-bbb.md\n"
            "rejected: なし"
        ),
        "condition_not_met",
        "status: completed",
        (
            "統合完了\n"
            "統合後のHEAD: 0123456789abcdef0123456789abcdef01234567\n"
            'adoptを延期したAWIとcommit: [{"awi":"20260101-ccc.md","commit":"0123456789abcdef0123456789abcdef01234567"}]\n'
            "adoptしたWI: 20260101-aaa.md, 20260101-bbb.md\n"
            "rejectしたWI: なし\n"
            '変更したエージェント向け文書: ["docs/example/exec.subagent.md"]'
        ),
        (
            "統合完了\n"
            "統合後のHEAD: 0123456789abcdef0123456789abcdef01234567\n"
            "保存した計画ファイル: []\n"
            "adoptしたWI: なし\n"
            "rejectしたWI: なし\n"
            "adoptを延期したAWIとcommit: []\n"
            "今回変更したエージェント向け文書: []\n"
            '累積で変更したエージェント向け文書: ["docs/example/exec.subagent.md"]'
        ),
        "状態: completed\nレビューしたHEAD: abc1234\n未解決の指摘数: 0",
        "続行できない理由: 認可範囲の外にある既存不良が変更範囲の検証を妨げる",
    ],
)
def test_allows_specified_return_formats(text: str):
    outcome, body = check_text(text)
    assert outcome is not CheckOutcome.WARN
    assert body is None


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        *((marker, CheckOutcome.WARN) for marker in _ENGLISH_DISCOURSE_MARKERS),
        (_make_mixed(14, 35), CheckOutcome.WARN),
        ("あ" * 50, CheckOutcome.PASS),
        ("あ word", CheckOutcome.SKIP),
        ("Done here.", CheckOutcome.WARN),
        ("Done.", CheckOutcome.SKIP),
        ("The task completed successfully.", CheckOutcome.WARN),
        ("Summary: done well", CheckOutcome.WARN),
        ("Summary: I fixed the hook and verified the tests.", CheckOutcome.WARN),
        ("/opt/project/hook.py was updated and all validation checks completed successfully.", CheckOutcome.WARN),
        ("status: checkpoint\ntype: review_round\nI reviewed the plan and found three issues to fix.", CheckOutcome.WARN),
        ("Next.jsの構成を確認する。" + "あ" * 50, CheckOutcome.PASS),
        ("`Now` は識別子である。" + "あ" * 50, CheckOutcome.PASS),
        ("Nowここから確認する。" + "あ" * 50, CheckOutcome.PASS),
    ],
)
def test_check_text_outcome(text: str, outcome: CheckOutcome) -> None:
    result, body = check_text(text)
    assert result is outcome
    assert (body is not None) == (outcome is CheckOutcome.WARN)

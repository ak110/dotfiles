"""process-loopの統括も公開PreToolUse hookで質問を拒否されないことを検証する。"""

import json

import pytest

from agent_toolkit._testing.pretooluse_support import _additional_context, _run

# 主体と起動環境の判定に必要なフィールドを持つ合成PreToolUse入力。
_QUESTION = {"questions": [{"question": "どちらにしますか？", "header": "方針", "options": [{"label": "A"}, {"label": "B"}]}]}
_PROCESS_LOOP = {"AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID": "loop-session"}


def _payload(session_id: str, **extra: str) -> dict[str, object]:
    return {
        "session_id": session_id,
        "hook_event_name": "PreToolUse",
        "tool_name": "AskUserQuestion",
        "tool_input": _QUESTION,
        "cwd": "/tmp",
        **extra,
    }


@pytest.mark.parametrize(
    ("session_id", "extra", "environment"),
    [
        ("loop-session", {}, _PROCESS_LOOP),
        ("other-session", {}, _PROCESS_LOOP),
        ("loop-session", {"agent_id": "subagent-1"}, _PROCESS_LOOP),
        ("loop-session", {}, {**_PROCESS_LOOP, "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}),
        ("loop-session", {}, {}),
    ],
    ids=["process-loop-main", "nested-claude", "subagent", "delegated-session", "interactive"],
)
def test_question_is_not_denied_because_of_process_loop(
    session_id: str, extra: dict[str, str], environment: dict[str, str]
) -> None:
    result = _run(
        _payload(session_id, **extra),
        {"AGENT_TOOLKIT_OWNER_SESSION": "", "AGENT_TOOLKIT_DELEGATED_SESSION": "0", **environment},
    )
    assert result.returncode == 0
    if result.stdout.strip():
        specific = json.loads(result.stdout).get("hookSpecificOutput", {})
        # 確認の前に読む資料の未取得による拒否は、起動環境によらない別の判定である。
        reason = specific.get("permissionDecisionReason", "")
        assert specific.get("permissionDecision") != "deny" or "confirm-with-user/SKILL.md" in reason


@pytest.mark.parametrize("category", ["目的", "要件", "選好", "認可", "ユーザー固有の値"])
def test_does_not_warn_for_complete_confirmation(category: str) -> None:
    question = {"question": f"確認区分: {category}: 実行先の指定\nどちらを使いますか？"}
    payload = dict(_payload("confirmation"), tool_input={"questions": [question]})
    result = _run(payload)
    assert result.returncode == 0
    assert "確認区分と対象がない" not in _additional_context(result)


def test_warns_once_for_only_missing_confirmation_fields_without_blocking_repetition() -> None:
    questions = [
        {"question": "統合順をどちらにしますか？"},
        {"question": "確認区分: 認可: 本番の更新許可\n更新してよいですか？"},
        {"question": "確認区分: 技術: テストの選定"},
        {"question": "確認区分: 選好:   "},
    ]
    payload = dict(_payload("repeated-confirmation"), tool_input={"questions": questions})
    first, repeated = _run(payload), _run(payload)
    assert first.returncode == repeated.returncode == 0
    for result in (first, repeated):
        assert "permissionDecision" not in json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
    context = _additional_context(first)
    assert context.count("確認区分と対象がない") == 1
    assert "質問1、質問3、質問4" in context
    assert "技術・`QCD`・既存の認可" in context
    assert "ツールや手続きを直して実行する案" in context


def test_other_tool_does_not_require_question_confirmation_field() -> None:
    result = _run({"tool_name": "ExitPlanMode", "tool_input": {"plan": "検査対象を確かめます。"}})
    assert result.returncode == 0
    assert "確認区分と対象がない" not in _additional_context(result)

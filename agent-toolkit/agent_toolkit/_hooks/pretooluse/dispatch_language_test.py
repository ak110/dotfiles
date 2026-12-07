# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""dispatch_languageの契約テスト。"""

import json
import sys

import pytest

from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.pretooluse_support import _run


class TestResponseLanguageCheck:
    @pytest.mark.parametrize(
        "tool_name,tool_input",
        [
            (
                "AskUserQuestion",
                {
                    "questions": [
                        {
                            "question": "確認区分: 選好: 対象範囲\nWhich option should we choose?",
                            "header": "確認",
                            "options": [],
                        }
                    ]
                },
            ),
            ("ExitPlanMode", {"plan": "Implement the planned changes."}),
        ],
    )
    def test_warns_about_english_user_facing_input(self, tool_name: str, tool_input: dict) -> None:
        result = _run({"tool_name": tool_name, "tool_input": tool_input})
        assert result.returncode == 0
        assert json.loads(result.stdout)["hookSpecificOutput"].get("permissionDecision") != "deny"
        reason = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        assert "日本語で書き直してください" in reason
        assert "原表記を保ち" in reason
        assert reason.count("判定できない") == 1
        assert "`Now`" not in reason and "`Next`" not in reason
        assert not result.stderr


@pytest.mark.parametrize(
    ("extra_payload", "expected_warned"),
    [({}, True), ({"turn_id": "codex-turn"}, False)],
    ids=["claude-code", "codex"],
)
def test_bash_drive_letter_path_warning_reaches_additional_context(
    monkeypatch: pytest.MonkeyPatch,
    extra_payload: dict[str, str],
    expected_warned: bool,
) -> None:
    """Windows上のClaude CodeのBashでは、PATHのドライブ文字形式の警告が`additionalContext`へ届く。

    Codexのpayload（`turn_id`を持つ）はPowerShellでシェルを実行するため警告しない。
    """
    monkeypatch.setattr(sys, "platform", "win32")
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": 'T="C:/x"; export PATH="$T/bin:$PATH"; command -v jq'},
        "session_id": "dispatch-drive-letter-path",
        **extra_payload,
    }
    result = _run(payload)
    assert result.returncode == 0
    out = result.stdout
    assert ("`PATH`へドライブ文字形式の要素" in out) is expected_warned

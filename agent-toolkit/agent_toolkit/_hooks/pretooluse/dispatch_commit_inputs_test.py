# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""dispatch_commit_inputsの契約テスト。"""

import json
import pathlib
import shlex

import pytest

from agent_toolkit._hooks.pretooluse import dispatch as pretooluse
from agent_toolkit._testing.dispatch_support import _denial_reason
from agent_toolkit._testing.dispatch_support import _existing_work_contract as _existing_work_contract


def _claude_commit_hook_payload(tmp_path: pathlib.Path, command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(tmp_path)}


def test_claude_commit_warning_lists_all_violations_for_variable_repository_path(
    capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path
) -> None:
    command = 'R=/repo; git -C $R add -- a.md && git -C $R commit -q -m "fix: 変更\n20261109-105107-001.md"'

    assert pretooluse.main(json.dumps(_claude_commit_hook_payload(tmp_path, command))) == 0

    reason = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "20261109-105107-001.md" in reason
    assert "空行" in reason


@pytest.mark.parametrize(
    ("message", "warned"),
    [
        ("件名", False),
        ("件名\n\nCo-Authored-By: 手書きの著者 <noreply@example.com>", False),
        ("件名\n本文", True),
    ],
)
def test_codex_commit_input_checks_format_without_blocking(
    capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, message: str, warned: bool
) -> None:
    command = f"git commit --no-verify -m {shlex.quote(message)}"
    payload = {**_claude_commit_hook_payload(tmp_path, command), "turn_id": "codex-turn", "model": "gpt-6.1-sol"}

    assert pretooluse.main(json.dumps(payload)) == 0

    output = capsys.readouterr().out
    specific = json.loads(output)["hookSpecificOutput"] if output else {}
    assert specific.get("permissionDecision") != "deny"
    assert ("空行" in specific.get("additionalContext", "")) is warned


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("git -C $R commit -F message.txt", id="relative-file-with-unknown-location"),
        pytest.param("git -c \"$CONFIG\" commit -m 'fix: 変更'", id="unknown-config-value"),
    ],
)
def test_claude_commit_does_not_judge_unresolved_message_inputs(
    capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, command: str
) -> None:
    """実行位置が不明な相対パスの本文と、メッセージに作用しうる語の未知語は、従来どおり判定しない。"""
    (tmp_path / "message.txt").write_text("fix: 変更\n", encoding="utf-8")

    assert pretooluse.main(json.dumps(_claude_commit_hook_payload(tmp_path, command))) == 0
    reason = _denial_reason(capsys.readouterr())
    assert "コミット先のリポジトリを解決できない" in reason

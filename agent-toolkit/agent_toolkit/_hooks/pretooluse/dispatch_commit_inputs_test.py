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
@pytest.mark.parametrize("hook_installed", [False, True])
def test_commit_input_checks_format_without_blocking(
    monkeypatch: pytest.MonkeyPatch, message: str, warned: bool, hook_installed: bool
) -> None:
    monkeypatch.setattr(pretooluse.commit_hook_environment, "commit_hook_installed", lambda **_: hook_installed)
    command = f"git commit --no-verify -m {shlex.quote(message)}"
    payload = {"turn_id": "codex-turn", "model": "gpt-6.1-sol", "reasoning_effort": "medium"}

    monkeypatch.setattr(pretooluse, "static_commit_body_safe", lambda *_: True)
    decision = pretooluse._decide_bash_tool(payload, {"command": command}, "", is_codex=True)

    assert decision.block is None
    assert any("空行" in item for item in decision.notices) is warned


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

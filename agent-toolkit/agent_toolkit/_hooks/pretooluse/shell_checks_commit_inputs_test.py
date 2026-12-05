# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""shell_checks_commit_inputsの契約テスト。"""

import json
import pathlib
import shlex

import pytest

from agent_toolkit._testing.pretooluse_support import _additional_context, _plan_file_state_env, _run
from agent_toolkit._testing.shell_checks_support import _denial_reason
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize("form", ["-a -m {message}", "-am {message}", "-am{message}", "-aF {file}"])
@pytest.mark.parametrize("correct", [False, True])
def test_bundled_commit_messages_reach_public_format_check(tmp_path, codex, form, correct):
    message = "件名\n\n本文" if correct else "件名\n本文"
    path = tmp_path / "message.txt"
    path.write_text(message, encoding="utf-8")
    command = "git commit " + form.format(message=shlex.quote(message), file=shlex.quote(str(path)))
    result = _run(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(tmp_path),
            **({"turn_id": "codex-turn"} if codex else {}),
        },
        env_overrides=_plan_file_state_env(tmp_path),
    )
    assert result.returncode == 0 and not result.stderr
    if correct:
        assert "permissionDecision" not in result.stdout
    else:
        assert "空行" in _additional_context(result)


@pytest.mark.parametrize("codex", [False, True])
@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("git grep -i -e pkill -- docs", False),
        ("git grep -iepkill -- docs", False),
        ("git grep -ie pkill -- docs", False),
        ("git grep -if pkill -- docs", True),
        ("git grep -iefoo -- pkill", True),
        ("git grep -iA1e pkill", False),
        ("git grep -O'pkill worker' -iefoo", True),
        ("git grep -xe pkill -- docs", True),
        ("git grep -iefoo -- docs; pkill worker", True),
        ('git grep -ie"$(pkill worker)" -- docs', True),
    ],
)
def test_bundled_search_patterns_preserve_public_process_protection(command, blocked, codex):
    """検索語と確定した引数だけを免除し、ファイル・pager・実行位置の保護を保つ。"""
    result = _run({"tool_name": "Bash", "tool_input": {"command": command}, **({"turn_id": "t"} if codex else {})})
    assert result.returncode == 0 and not result.stderr
    if blocked:
        assert "パターン一致によるプロセス終了" in _denial_reason(result)
    else:
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ('git commit -F {file} -- "$PATHSPEC"', True),
        ('git commit "$OPT" -F {file}', False),
        ('git commit -F "$MESSAGE"', False),
        ('R=/repo; git -C $R add -- a.md && git -C $R commit -q -m "件名\n本文"', True),
        ('git -C "$R" commit -q -m "件名\n本文"', True),
        ('git --git-dir "$R/.git" --work-tree "$R" commit -m "件名\n本文"', True),
        ("git -C $R commit -F {file}", True),
        ("git -C $R commit -F message.txt", False),
        ("git -C $R commit --file=message.txt", False),
        ('git --git-dir "$R/.git" commit -F message.txt', False),
        ('git -c "$CONFIG" commit -m "件名\n本文"', False),
        ('git --namespace $NS commit -m "件名\n本文"', False),
        ('git --git-dir=$R/.git commit -m "件名\n本文"', False),
        ('git $OPTION commit -m "件名\n本文"', False),
    ],
)
def test_commit_message_is_judged_only_when_its_content_is_known(tmp_path: pathlib.Path, command: str, warned: bool) -> None:
    message = tmp_path / "message.txt"
    message.write_text("件名\n本文\n", encoding="utf-8")
    command = command.replace("{file}", shlex.quote(str(message)))
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}})
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}
    text = output.get("permissionDecisionReason", "") + output.get("additionalContext", "")
    assert ("空行" in text) is warned

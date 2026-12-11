# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""shell_checks_heredocの契約テスト。"""

import json
import pathlib
import re

import pytest

from agent_toolkit._testing.pretooluse_support import _additional_context, _plan_file_state_env, _run
from agent_toolkit._testing.shell_checks_support import _denial_reason
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract

_HEREDOC_DELIMITERS = [
    pytest.param("<<EOF", "EOF", True, id="unquoted"),
    pytest.param("<<'EOF'", "EOF", False, id="single-quoted"),
    pytest.param('<<"EOF"', "EOF", False, id="double-quoted"),
    pytest.param("<<\\EOF", "EOF", False, id="backslash"),
    pytest.param('<<E"OF"', "EOF", False, id="partially-quoted"),
    pytest.param("<<-EOF", "\tEOF", True, id="strip-tabs"),
]


_HEREDOC_BODIES = [
    pytest.param("`echo RAN`", "`echo RAN`", id="backtick"),
    pytest.param("see $(echo RAN) here", "$(echo RAN)", id="dollar-paren"),
    pytest.param("\\`echo RAN\\` and \\$(echo RAN)", None, id="escaped"),
    pytest.param("$HOME and ${HOME}", None, id="variable"),
    pytest.param("$((1 + 2))", None, id="arithmetic"),
]


class TestBashHeredocLiteralExclusion:
    def test_pattern_kill_in_heredoc_body_is_not_blocked(self, tmp_path: pathlib.Path) -> None:
        result = _run(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "cat <<'EOF'\nkillall は所有権を確認できない\nEOF"},
                "session_id": "heredoc-pattern-kill",
            },
            _plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_pattern_kill_before_heredoc_is_still_blocked(self, tmp_path: pathlib.Path) -> None:
        result = _run(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "killall worker; cat <<'EOF' > /tmp/doc.md\ntext\nEOF"},
                "session_id": "heredoc-pattern-kill-before",
            },
            _plan_file_state_env(tmp_path),
        )
        assert "パターン一致によるプロセス終了" in _denial_reason(result)

    @pytest.mark.parametrize("delimiter", ["\\EOF", 'E"OF"', "'EOF'"])
    def test_quoted_delimiter_heredoc_keeps_following_commands_checked(self, tmp_path: pathlib.Path, delimiter: str) -> None:
        result = _run(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"cat <<{delimiter}\ntext\nEOF\npkill -f worker"},
                "session_id": "heredoc-quoted-delimiter",
            },
            _plan_file_state_env(tmp_path),
        )
        assert "pkill" in _denial_reason(result)


class TestBashUnquotedHeredocSubstitution:
    @pytest.mark.parametrize(
        ("operator", "body", "blocked"),
        [
            ("<<EOF", "$(pkill -f worker)", True),
            ("<<<foo; cat <<EOF", "$(pkill -f worker)", True),
            ("<<EOF", "$\\\n(pkill -f worker)", True),
            ("<<EOF", "`killall worker`", True),
            ("<<EOF", "\\$(pkill -f worker)", False),
            ("<<EOF", "pkill -f worker", False),
            ("<<'EOF'", "$(pkill -f worker)", False),
        ],
    )
    def test_process_protection_checks_only_executed_text(self, tmp_path, operator, body, blocked):
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": f"cat {operator}\n{body}\nEOF"}},
            _plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0 and not result.stderr
        specific = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
        if blocked:
            assert "パターン一致によるプロセス終了" in _denial_reason(result)
        else:
            assert specific.get("permissionDecision") != "deny"

    @pytest.mark.parametrize(("operator", "terminator", "expands"), _HEREDOC_DELIMITERS)
    @pytest.mark.parametrize(("body", "substitution"), _HEREDOC_BODIES)
    @pytest.mark.cpu_limit(
        1.75,
        reason=("heredoc展開の拒否と非展開側の通過を、同じ公開Pre入口で検証する（Linux限定再確認のCPU合計最大0.707秒）。"),
    )
    def test_unquoted_heredoc_substitution(
        self,
        tmp_path: pathlib.Path,
        operator: str,
        terminator: str,
        expands: bool,
        body: str,
        substitution: str | None,
    ) -> None:
        indent = "\t" if operator.startswith("<<-") else ""
        command = f"cat > out.md {operator}\n{indent}{body}\n{terminator}\necho done"
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "heredoc-substitution"},
            _plan_file_state_env(tmp_path),
        )
        if expands and substitution is not None and substitution.startswith("\x60"):
            assert substitution in _denial_reason(result)
        elif expands and substitution is not None:
            assert "deny" not in result.stdout
            assert substitution in _additional_context(result)
        else:
            assert result.returncode == 0
            assert not _additional_context(result)
            assert result.stderr == ""

    @pytest.mark.parametrize(
        ("command", "substitution"),
        [
            pytest.param(
                "D=/tmp/x\ncat > $D/handoff.md <<EOF\n- 保存は`atk wi add --type=awi --body-file=$D/r1-draft.md`で行う\nEOF",
                "`atk wi add --type=awi --body-file=$D/r1-draft.md`",
                id="incident",
            ),
            pytest.param("bash -c 'cat <<EOF\n`date`\nEOF'", "`date`", id="bash-c"),
            pytest.param("x=$(cat <<EOF\n$(date)\nEOF\n)", "$(date)", id="command-substitution"),
            pytest.param("cat <<EOF\nline\n$(date)", "$(date)", id="unterminated"),
        ],
    )
    def test_substitution_in_nested_or_unterminated_heredoc(
        self, tmp_path: pathlib.Path, command: str, substitution: str
    ) -> None:
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "heredoc-substitution-nested"},
            _plan_file_state_env(tmp_path),
        )
        if substitution.startswith("\x60"):
            assert substitution in _denial_reason(result)
        else:
            assert "deny" not in result.stdout
            assert substitution in _additional_context(result)

    @pytest.mark.parametrize("codex", [False, True])
    @pytest.mark.parametrize("backtick", [False, True])
    def test_combined_command_denied_only_for_backticks(self, tmp_path, codex, backtick):
        body = "`printf text`\n$(git rev-parse HEAD)" if backtick else "$(git rev-parse HEAD)"
        command = f"cat > note.md <<EOF\n{body}\nEOF\nprintf done"
        result = _run(
            {
                "tool_name": "exec_command" if codex else "Bash",
                "tool_input": {"command": command},
                **({"turn_id": "codex-turn"} if codex else {}),
            },
            _plan_file_state_env(tmp_path),
        )
        if backtick:
            reason = _denial_reason(result)
            assert body.splitlines()[0] in reason
            assert "$(git rev-parse HEAD)" in reason
            assert "ファイルの作成や連結した処理を含め" in reason
            assert "このコマンドは全体が実行されていない" not in reason
            assert "区切り語を引用してください" in reason
        else:
            assert "deny" not in result.stdout
            assert body in _additional_context(result)

    @pytest.mark.parametrize("codex", [False, True])
    def test_oversized_block_keeps_the_scope_of_denial(self, tmp_path: pathlib.Path, codex: bool) -> None:
        body = "\n".join(f"`printf 'sample-{index:02}-{('x' * 220)}'`" for index in range(20))
        result = _run(
            {
                "tool_name": "exec_command" if codex else "Bash",
                "tool_input": {"command": f"cat <<EOF\n{body}\nEOF"},
                "session_id": "large-denial",
                **({"turn_id": "codex-turn"} if codex else {}),
            },
            _plan_file_state_env(tmp_path),
        )
        reason = _denial_reason(result)
        assert "ファイルの作成や連結した処理を含め" in reason
        assert "呼び出し全体を実行しなかった" in reason
        assert (reason + _additional_context(result)).count("ファイルの作成や連結した処理を含め") == 1

    def test_long_substitution_list_keeps_recovery_action(self, tmp_path: pathlib.Path) -> None:
        substitutions = "\n".join(f"$(printf 'sample-{index:02}-{('x' * 70)}')" for index in range(16))
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": f"cat <<EOF\n{substitutions}\nEOF"}, "session_id": "long-heredoc"},
            _plan_file_state_env(tmp_path),
        )
        context = _additional_context(result)
        assert result.returncode == 0
        assert "sample-00-" in context
        assert "sample-15-" in context
        assert "区切り語を引用してください" in context
        assert "deny" not in result.stdout

    def test_oversized_substitution_list_keeps_recovery_action_in_full_output(self, tmp_path: pathlib.Path) -> None:
        substitutions = "\n".join(f"$(printf 'record-{index:02}-{('x' * 220)}')" for index in range(16))
        result = _run(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"cat <<EOF\n{substitutions}\nEOF"},
                "session_id": "oversized-heredoc",
            },
            _plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0
        context = _additional_context(result)
        assert "record-15-" not in context
        reference = re.search(r"`([^`]+hook-context-[0-9a-f]+\.md)`", context)
        assert reference is not None
        saved = pathlib.Path(reference[1]).read_text(encoding="utf-8")
        assert "record-00-" in saved and "record-15-" in saved
        assert "区切り語を引用してください" in saved
        assert "deny" not in result.stdout

    def test_here_string_substitution_is_not_blocked(self, tmp_path: pathlib.Path) -> None:
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": 'cat <<< "$(date)"'}, "session_id": "here-string"},
            _plan_file_state_env(tmp_path),
        )
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

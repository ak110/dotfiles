import re
from pathlib import Path

import pytest

from agent_toolkit._common.output_policy import GUIDANCE_STATE
from agent_toolkit._common.session_state import read_state
from agent_toolkit._hooks.notice import defer_delivery
from agent_toolkit._testing.helpers import auto_message_opening_attributes
from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract


class TestBashOptionAfterTerminator:
    @pytest.mark.parametrize(
        ("command", "expected_token"),
        [
            ("rg -l -F -- 'x' --glob '*.py' .", "--glob"),
            ("rg -n -- 'テストコード' . --type-not markdown", "--type-not"),
            ("grep -rl -F -- 'x' --include='*.md' docs", "--include=*.md"),
            ("git grep -l -F -- 'x' --cached", "--cached"),
            ("git log -- path --oneline", "--oneline"),
            ("git -C /tmp/repo diff -- a.py --stat", "--stat"),
            ("cd /tmp && rg -- x y -g '*.md'", "-g"),
            ("git grep -c -F -- 'X' -- --glob", "--glob"),
            ("git diff --stat a b -- $(printf path.py) --stat", "--stat"),
            ("git grep -c -F -e 'X' -- --glob", "--glob"),
            ("git grep -i -e foo -- --glob", "--glob"),
            ("git grep -iefoo -- --glob", "--glob"),
            ("git grep -ie foo -- --glob", "--glob"),
            ("git grep -if patterns.txt -- --glob", "--glob"),
            ("git grep -ie -- -- --glob", "--glob"),
            ("rg -c -F -e 'X' -- --glob", "--glob"),
            ("rg -n -e foo -- --glob", "--glob"),
            ("rg needle -- --glob '*.rs'", "--glob"),
            ("grep -rn needle -- --include='*.rs' src", "--include"),
            ("egrep needle -- -n src", "-n"),
            ("fgrep needle -- -i src", "-i"),
            ("rg -.eneedle -- --glob", "--glob"),
            ("grep -2eneedle -- --include", "--include"),
            ("grep -Te needle -- -n", "-n"),
            ("egrep -3f patterns -- -n", "-n"),
            ("fgrep -Tfpatterns -- -n", "-n"),
            ("rg -Seexpr -- --glob", "--glob"),
            ("rg -Nfpatterns -- -n", "-n"),
            ("rg -nefoo -- --glob", "--glob"),
            ("rg -ne foo -- --glob", "--glob"),
            ("grep -inefoo -- --include", "--include"),
            ("rg -nfpatterns.txt -- --glob", "--glob"),
            ("rg -ne -- -- --glob", "--glob"),
            ("grep -rc -F -e 'X' -- --include", "--include"),
            ("rg -c -F --regexp=X -- --glob", "--glob"),
            ("grep -rc -F -f patterns.txt -- --include", "--include"),
            ("case value in one) rg -l -F -- 'x' --glob '*.py' .;; esac", "--glob"),
            ("rg -c -F -- 'x' '>' --glob '*.py' .", "--glob"),
            ("git log -- path '>' --oneline", "--oneline"),
        ],
    )
    @pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
    def test_warns_options_after_terminator(self, command: str, expected_token: str, extra_payload: dict[str, str]):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}, **extra_payload})
        assert result.returncode == 0
        assert auto_message_opening_attributes(_additional_context(result))["source"] == "pretooluse"
        assert expected_token in _additional_context(result)
        assert "`--`より前へ移し" in _additional_context(result)

    @pytest.mark.parametrize(
        "command",
        [
            "rg -n -- '-foo' path",
            "rg -l -F --glob '*.md' -- 'オプション終端' docs/development",
            "grep -rn -- '--all' docs",
            "git log --oneline -- path",
            "git diff --stat -- a.py b.py",
            "uv run --frozen pytest -- -x",
            "atk run-script session-review-prepare -- --name example /tmp/plan.md",
            "rg --glob '*.rs' -- -word src",
            "rg -.g '*.rs' -- -word src",
            "rg -ST rust -- -word src",
            "grep -Tm 2 -- -word src",
            "rg --type rust -- -word src",
            "grep --include '*.rs' -- -word src",
            "echo 'rg -- x --glob y'",
            "cat - -- file",
            "rg -n -- pattern - ",
            "git grep -c -F -- 'X' -- agent-toolkit/share",
            "git grep -c -F -- 'X' HEAD -- agent-toolkit/share",
            "git grep -c -F -- '-n' agent-toolkit/share",
            "git grep -c -F -- -n -- agent-toolkit/share",
            "git grep -c -F -e 'X' -- agent-toolkit/share",
            "git grep -c -F 'X' -- agent-toolkit/share",
            "git grep -ie -- agent-toolkit/share",
            "git grep -iA 2 -- -n -- agent-toolkit/share",
            "rg -ne -- agent-toolkit/share",
            "grep --regexp -- /dev/null",
            "git diff --stat a b -- $(git diff --name-only c d) | tail -3",
            "git show --stat HEAD -- `git diff --name-only HEAD~1 HEAD`",
            "git diff --stat a b -- <(git diff --name-only c d)",
            'git diff --stat a b -- "$(git diff --name-only c d)"',
            "rg -n -F -- x $(git diff --name-only HEAD~1 HEAD)",
            'git diff -- a b $(printf "%s" "$(git diff --name-only c d)")',
        ],
    )
    def test_allows_data_or_downstream_options(self, command: str):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert result.returncode == 0
        assert "オプション終端" not in _additional_context(result)


def test_search_guidance_shortens_after_delivery_and_keeps_changed_diagnosis() -> None:
    session_id = "search-guidance"
    payload = {"session_id": session_id, "tool_name": "Bash", "tool_input": {"command": "rg -- word --glob '*.md'"}}
    with defer_delivery():
        unsent = _run(payload)
    assert "検索パターンとパスだけ" in _additional_context(unsent)
    assert not read_state(session_id).get(GUIDANCE_STATE)
    first = _run(payload)
    assert "検索パターンとパスだけ" in _additional_context(first)
    repeated = _run(payload)
    repeat_context = _additional_context(repeated)
    assert "--glob" in repeat_context and "1件" in repeat_context
    assert len(repeat_context) < len(_additional_context(first))
    assert "--glob" not in _additional_context(_run(payload))

    changed = _run({**payload, "tool_input": {"command": "rg -- word --ignore-case --hidden"}})
    changed_context = _additional_context(changed)
    assert all(value in changed_context for value in ("--ignore-case", "--hidden", "2件"))
    assert "検索パターンとパスだけ" not in changed_context
    other = _run({**payload, "agent_id": "search-delegate"})
    assert "検索パターンとパスだけ" in _additional_context(other)


def test_atk_output_loss_shows_the_repeat_count_for_another_command() -> None:
    session_id = "atk-output-loss-repeat"
    base = {"session_id": session_id, "turn_id": "codex-turn", "tool_name": "Bash"}
    first = _additional_context(_run({**base, "tool_input": {"command": "atk wi list | head"}}))
    second = _additional_context(_run({**base, "tool_input": {"command": "atk agents list | head -c 3000"}}))
    assert "直接受領できない" in first and "回目" not in first
    assert "直接受領できない" in second and "この原因の警告は2回目" in second
    plain = _additional_context(_run({**base, "tool_input": {"command": "atk wi list"}}))
    assert "直接受領できない" not in plain
    again = _additional_context(_run({**base, "tool_input": {"command": "atk wi show x.md | tail"}}))
    assert "直接受領できない" in again and "処置したが" in again, "パイプなしの実行を処置として扱う"


@pytest.mark.parametrize("fields", [{}, {"turn_id": "codex-turn"}, {"runtime": "agy"}], ids=["claude-code", "codex", "agy"])
@pytest.mark.parametrize(
    "command",
    [
        "atk agents wait --help | head -20",
        "atk agents wait -h 2>&1 | tail -3",
        "atk wi --help | grep list",
        "atk wi edit --help | head -70",
        "atk wi list --help > help.txt",
    ],
)
def test_help_may_be_narrowed_on_every_host(command: str, fields: dict[str, str]) -> None:
    result = _run(
        {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "help", **fields},
        env_overrides={"CLAUDECODE": "1"},
    )
    assert "直接受領できない" not in _additional_context(result)


_LOST_IN_CLAUDE_CODE = {
    "atk agents wait &",
    "atk agents wait >/dev/null",
    "atk agents wait 1>/dev/null",
    'atk agents wait &>"/dev/null"',
    "atk agents wait &>>/dev/null",
    "env X=1 /opt/tools/atk agents wait >'/dev/null' &",
    "atk agents wait 1>\\\n/dev/null",
    "(atk agents wait; printf done) &",
    "(atk agents wait) >/dev/null",
    "printf '%s' `atk agents wait >/dev/null`",
    "cat <(atk agents wait >/dev/null)",
    "sh -c 'atk agents wait &'; printf done",
    "atk agents wait >/dev/null 2>&1",
    "while test -f marker; do atk agents wait; done &",
}


class TestBashAtkOutputLoss:
    @pytest.mark.parametrize(
        "command",
        [
            "atk agents wait &",
            "atk agents wait >/dev/null",
            "atk agents wait 1>/dev/null",
            'atk agents wait &>"/dev/null"',
            "atk agents wait &>>/dev/null",
            "env X=1 /opt/tools/atk agents wait >'/dev/null' &",
            "atk agents wait 1>\\\n/dev/null",
            "atk agents list 2>&1 | head -c 3000",
            "atk wi list | jq .",
            "A=/opt/atk; $A wi list | head",
            'A=/opt/atk; "$A" wi list > result',
            "atk agents list |& head -c 3000",
            "atk wi show sample.md | tee result",
            "(atk agents wait; printf done) &",
            "(atk agents wait) >/dev/null",
            "{ atk wi list; printf done; } | head",
            "printf '%s' \"$(atk wi list | head)\"",
            "printf '%s' `atk agents wait >/dev/null`",
            "cat <(atk agents wait >/dev/null)",
            "sh -c 'atk agents wait &'; printf done",
            "atk agents wait >/dev/null 2>&1",
            "atk wi add --dry-run --body-file body.md > dryrun.out 2> dryrun.err",
            "atk wi show sample.md >> saved.out",
            "atk wi list 2>/dev/null",
            "atk run-script report-completion-check -- report.md > out.txt 2>&1",
            "atk wi list &>saved.out",
            "atk agents wait 2>/dev/null",
            "atk agents wait 2>&1",
            "atk agents wait >saved.stdout 2>saved.stderr",
            "atk agents wait >/dev/null >saved.stdout",
            "atk agents wait >/dev/null 1>&2",
            "(atk agents wait >saved.stdout) >/dev/null",
            "atk agents list >saved.stdout | head",
            "atk agents list >saved.stdout |& head",
            "atk agents list >saved.stdout 2>&1 | head",
            "atk agents wait >$OUTPUT",
            "atk wi process-loop status > status.out",
            "atk wi process-loop stop 2>&1",
            "atk agents logs sample > logs.out",
            "for item in one; do atk wi list; done | cat",
            "for ((i=0;i<2;i++)); do atk wi list; done > out.log",
            "select item in one; do atk wi list; done 2> errors.log",
            "while test -f marker; do atk agents wait; done &",
            "until test -f marker; do atk wi list; done |& cat",
            "if test -f marker; then atk wi list; elif test -d marker; then git status; else cat marker; fi > out.log",
            "case value in one) atk wi list;; esac | cat",
            "for item in one; do if test -f marker; then atk wi list; fi; done 2>&1",
        ],
    )
    @pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
    def test_atk_output_loss_is_warned(self, command: str, extra_payload: dict[str, str]) -> None:
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": command}, **extra_payload},
            env_overrides={"CLAUDECODE": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"},
        )
        assert result.returncode == 0
        if not extra_payload and command not in _LOST_IN_CLAUDE_CODE:
            assert "直接受領できない" not in _additional_context(result), "Claude Codeでは送り先へ全文が届く"
            return
        assert auto_message_opening_attributes(_additional_context(result))["source"] == "pretooluse"
        assert "結果と終了状態を直接受領できない入力" in _additional_context(result)
        background = not extra_payload and re.search(r"(?<![>&|])&(?![>&\d])", command) is not None
        assert ("run_in_background" in _additional_context(result)) is background
        context = _additional_context(result)
        assert "次回の呼び出しでは" in context and "サブコマンドと引数は変えずに" in context
        assert "再発行" not in context and "再実行" not in context
        assert "--output-file" not in _additional_context(result)
        assert "複数対象" not in _additional_context(result)

    @pytest.mark.parametrize(
        "command",
        [
            "atk agents wait",
            "atk serve --host 127.0.0.1 --port 28991 > serve.log 2>&1",
            "atk wi process-loop > loop.log 2>&1",
            "atk wi process-loop --no-update &>loop.log",
            "atk agents logs sample --follow > logs.out 2>&1",
            "printf data | atk wi add --body-file body.md",
            "printf data | atk agents wait",
            "atk agents list --count=1",
            "atk config get execute_model chores_model",
            "atk wi show first.md second.md --skip-pull --summary-only",
            "atk wi show 20261004-004833-001.md --skip-pull",
            "head -c 3000 output.jsonl",
            "atk agents list && printf done",
            "atk agents list || printf failed",
            "printf '%s' 'atk agents wait >/dev/null &'",
            "rg -F -- 'atk wi list | jq .' records.txt",
            "cat <<'EOF'\natk agents wait >/dev/null &\natk wi list | head\nEOF",
            "printf '%s' '$(atk agents wait &)'",
            r"printf '%s' \$\(atk\ agents\ wait\ \&\)",
            "$(printf atk) agents wait &",
            "$PROGRAM agents wait &",
            "if false; then A=/opt/atk; fi; $A wi list | head",
            "A=/opt/atk; A=/opt/other; $A wi list > result",
            "((atk)) | head",
            '"X=1" atk agents wait &',
            'A=1 "B=2" atk agents list | head',
            'printf "%s" "${VALUE:-$(atk wi list | head)}"',
            'printf "%s" "$(atk wi list --count)"',
            'bash -c "$COMMAND"',
            "printf data | head; atk agents wait",
            "atk agents wait; printf done &",
            "for item in one; do atk wi list; done",
            "if test -f marker; then atk serve; fi > serve.log 2>&1",
            "unused() { atk wi list; }; git status",
            "function unused { atk wi list; }; git status",
        ],
    )
    def test_atk_literal_and_supported_outputs_are_allowed(self, command: str) -> None:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert result.returncode == 0
        assert "結果と終了状態を直接受領できない入力" not in _additional_context(result)

    def test_corrected_atk_invocation_is_allowed(self) -> None:
        blocked = _run({"tool_name": "Bash", "tool_input": {"command": "atk agents wait >/dev/null &"}})
        assert blocked.returncode == 0
        context = _additional_context(blocked)
        assert "次回の呼び出しでは" in context and "サブコマンドと引数は変えずに" in context
        assert context.count("単独で実行してください") == 1
        assert "再発行" not in context and "再実行" not in context
        assert "シェルの`&`" in _additional_context(blocked)
        assert "リダイレクト" in _additional_context(blocked)
        allowed = _run({"tool_name": "Bash", "tool_input": {"command": "atk agents wait", "run_in_background": True}})
        assert allowed.returncode == 0

    @pytest.mark.parametrize(
        ("fields", "host_background"), [({}, True), ({"turn_id": "codex"}, False), ({"runtime": "agy"}, False)]
    )
    def test_background_wait_advice_only_names_options_available_for_host(self, fields, host_background):
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": "atk agents wait > results.txt &"}, **fields},
            env_overrides={"CLAUDECODE": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"},
        )
        context = _additional_context(result)
        assert result.returncode == 0
        assert context.count("次回の呼び出しでは") == 1
        assert ("出力のリダイレクトを外し" in context) is bool(fields) and "パイプ" not in context
        assert ("run_in_background" in context) is host_background
        assert "timeout=600000" not in context

    @pytest.mark.parametrize(("fields", "claude_timeout"), [({}, True), ({"turn_id": "t"}, False), ({"runtime": "agy"}, False)])
    def test_wait_foreground_timeout_only_applies_to_claude(self, fields, claude_timeout):
        result = _run(
            {"tool_name": "Bash", "tool_input": {"command": "atk agents wait &"}, **fields},
            env_overrides={"CLAUDECODE": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"},
        )
        context = _additional_context(result)
        assert "フォアグラウンド" in context and "run_in_background" not in context
        assert ("timeout=600000" in context) is claude_timeout

    @pytest.mark.parametrize(
        ("command", "redirected"),
        [
            ("atk wi list 2> errors.txt | cat", True),
            ("atk wi list 2>&1 | cat", True),
            ("(atk wi list) 2> errors.txt | cat", True),
            ("atk wi list |& cat", False),
        ],
    )
    def test_retained_pipe_and_redirect_are_reported_together(self, command, redirected):
        result = _run({"turn_id": "codex-turn", "tool_name": "Bash", "tool_input": {"command": command}})
        context = _additional_context(result)
        assert result.returncode == 0
        assert "パイプ" in context and ("リダイレクト" in context) is redirected
        assert context.count("次回の呼び出しでは") == 1

    @pytest.mark.parametrize(
        ("command", "warned"),
        [
            ("atk wi list --state=all | grep 20261222", False),
            ("atk wi list 2>&1 | tail", False),
            ("atk wi list |& cat", False),
            ("atk agents wait | tail -120", False),
            ("atk agents wait 2>&1 | head -c 3000", False),
            ("atk agents wait | cut -c1-200", False),
            ("atk agents wait 2>/dev/null", False),
            ("atk agents wait >/dev/null", True),
            ("atk agents wait &", True),
            ("atk wi list > saved.txt", False),
            ("atk wi list 2>/dev/null | grep x", False),
            ("atk agents wait > saved.txt", False),
        ],
    )
    @pytest.mark.parametrize("fields", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
    def test_claude_code_destination_keeps_the_full_output(self, command, warned, fields):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}, **fields}, env_overrides={"CLAUDECODE": "1"})
        assert ("直接受領できない" in _additional_context(result)) is (warned or bool(fields))


@pytest.mark.parametrize("fields", [{"turn_id": "codex"}, {"runtime": "agy"}])
def test_verification_output_files_are_allowed_but_loss_is_warned(fields: dict[str, str]) -> None:

    guide = Path(__file__).resolve().parents[4] / ".claude/skills/develop-dotfiles/references/verification-execution.md"
    example = guide.read_text(encoding="utf-8").split("### 操作例2")[1].split("```bash")[1].split("```")[0]
    assert "atk run-script verification -- run" in example
    for command, warning in [
        (example, False),
        ("atk wi show sample.md | head -3", True),
        ("atk run-script verification -- run a.py > /dev/null", True),
        ("atk run-script verification -- run a.py >out 2>/dev/null", True),
        ("atk run-script verification -- run a.py | head -3", True),
    ]:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}, **fields})
        assert result.returncode == 0
        assert ("結果と終了状態を直接受領できない入力" in _additional_context(result)) is warning, command

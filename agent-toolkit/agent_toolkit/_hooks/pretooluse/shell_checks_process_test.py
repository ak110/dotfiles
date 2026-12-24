import json
import os
import re
import subprocess

import pytest

from agent_toolkit._hooks.pretooluse import shell_checks
from agent_toolkit._hooks.pretooluse.shell_checks_process import (
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
    _runs_arguments,
)
from agent_toolkit._testing.helpers import auto_message_opening_attributes
from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _denial_reason
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract


def test_read_only_awk_arguments_are_classified_as_data() -> None:
    assert not _runs_arguments("awk", ("awk", "{print}", "input.txt"))


class TestBashProcessKillByPattern:
    @pytest.mark.parametrize("codex", [False, True])
    @pytest.mark.parametrize(
        "command",
        [
            "cat -- /tmp/pkill/output.log",
            "cat -- '/tmp/killall/output.log'",
            "cat -- /tmp/pkill/output.log > /tmp/result.log",
            "printf '%s' /tmp/killall/output.log",
            "ls -- /tmp/pkill/output.log",
            "grep -n needle /tmp/pkill/output.log",
            "cat -- pkill.log",
            "wc -l killall.txt pkill-notes.md",
            'head -n 5 "/tmp/pkill dir/output.log"',
            "cat -- /usr/bin/pkill",
            "grep -n pkill /tmp/worker.log",
            "rg -F killall -- /tmp/worker.log",
            "tail -n 20 /tmp/pkill",
            "sed -n '1,20p' /tmp/pkill",
            "awk '{print}' /tmp/killall",
        ],
    )
    def test_normal_path_arguments_are_not_process_termination(self, tmp_path, command, codex):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, **({"turn_id": "t"} if codex else {})}
        result = _run(payload)
        (tmp_path / "normal-path-public-output.json").write_text(
            json.dumps({"payload": payload, "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}),
            encoding="utf-8",
        )
        assert result.returncode == 0 and not result.stderr
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    @pytest.mark.parametrize("codex", [False, True])
    @pytest.mark.parametrize(
        "command",
        [
            "xargs /usr/bin/pkill -f worker",
            "/usr/bin/env /usr/bin/pkill -f worker",
            "find . -exec /usr/bin/pkill -f worker \\;",
            "cat /tmp/pkill/output.log; killall worker",
            "cat /tmp/pkill/output.log $(pkill worker)",
            "sudo pkill worker",
            "timeout 5 killall worker",
            "sh -c 'pkill worker'",
            "python3 -c 'import os; os.system(\"pkill worker\")'",
            "cat pkill.log | xargs killall",
            "docker exec worker pkill -f app",
            "mise exec -- pkill -f worker",
            "npm exec -- killall worker",
            "rg --pre pkill needle /tmp/worker.log",
            "sed -e '1e pkill worker' /tmp/worker.log",
            "awk 'BEGIN{system(\"pkill worker\")}'",
        ],
    )
    def test_path_data_does_not_exempt_executable_termination(self, tmp_path, command, codex):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, **({"turn_id": "t"} if codex else {})}
        result = _run(payload)
        (tmp_path / "process-kill-public-output.json").write_text(
            json.dumps({"payload": payload, "returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}),
            encoding="utf-8",
        )
        assert "パターン一致によるプロセス終了" in _denial_reason(result)

    @pytest.mark.parametrize(
        "command",
        [
            'pkill -f "codex exec"',
            "killall python",
            "pkill node",
        ],
    )
    def test_blocks(self, command: str):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        reason = _denial_reason(result)
        assert auto_message_opening_attributes(reason)["source"] == "pretooluse"

        assert "`kill <PID>`" in reason
        assert "`p[k]ill`" in reason
        assert not _check_bash_process_kill_by_pattern("echo p[k]ill")

    def test_kill_by_pid_allowed(self):
        result = _run({"tool_name": "Bash", "tool_input": {"command": "kill 12345"}})
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_unrelated_command_allowed(self):
        result = _run({"tool_name": "Bash", "tool_input": {"command": "echo killall-report"}})
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    @pytest.mark.parametrize(
        "command",
        [
            'grep -rn "killall" /tmp/x',
            'grep -n "pkill\\|kill" /tmp/x',
            "rg -n pkill agent-toolkit/",
            "rg -g '*.{md,py}' pkill .",
            "git grep -n -F 'pkill' -- agent-toolkit",
            "git grep --max-depth 1 pkill -- agent-toolkit",
            "git grep --threads 2 pkill -- agent-toolkit",
            "git log -S 'killall' --oneline",
            "git -C /tmp grep -n -F 'pkill' -- agent-toolkit",
            "git -C /tmp log -S 'killall' --oneline",
            "git grep -e 'pkill' -e 'killall' -- agent-toolkit",
            "git grep -n -F -- 'pkill' agent-toolkit",
            "git grep -n -F -- 'pkill' -- agent-toolkit",
            "git log --grep='pkill' --oneline",
            "git log -S pkill --oneline",
            "rg -n 'p[k]ill' agent-toolkit/",
            "echo killall-report",
            "kill 12345",
            "cat <<'EOF'\npkill -f worker\nEOF",
        ],
    )
    def test_allows_literal_argument_matches(self, command: str) -> None:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert result.returncode == 0
        specific = json.loads(result.stdout).get("hookSpecificOutput", {}) if result.stdout else {}
        assert specific.get("permissionDecision") != "deny"

    def test_required_git_grep_options_match_help(self) -> None:
        result = subprocess.run(
            ["git", "grep", "-h"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "LC_ALL": "C"},
            check=False,
        )
        assert result.returncode in {0, 129}
        required: set[str] = set()
        for line in (result.stdout + result.stderr).splitlines():
            declaration = re.match(r"^\s+(-.*?)\s+<[^>]+>", line)
            if declaration is not None:
                required.update(re.findall(r"--?[\w-]+", declaration.group(1).replace("[no-]", "")))
        assert required
        supported = (
            shell_checks._GIT_GREP_VALUED_OPTIONS
            | shell_checks._GIT_GREP_PATTERN_OPTIONS
            | shell_checks._GIT_GREP_PATTERN_FILE_OPTIONS
        )
        assert required <= supported

    @pytest.mark.parametrize(
        "command",
        [
            'pkill -f "codex exec"',
            "killall python",
            'sh -c "pkill -f worker"',
            "sh -c 'sh -c \"pkill x\"'",
            '/bin/sh -c "pkill -f worker"',
            "xargs pkill",
            "timeout 5 pkill x",
            "env FOO=1 killall python",
            "sudo -n pkill x",
            "/usr/bin/pkill -f x",
            "$(echo pkill) -f worker",
            "echo $(pkill -f worker)",
            "echo $( pkill -f worker )",
            'rg "$(pkill -f worker)" .',
            'git grep "$(echo pkill)"',
            "git grep --open-files-in-pager='pkill -f worker' needle",
            "echo ok\npkill -f worker",
            "/usr/bin/env pkill -f worker",
            "echo <( pkill -f worker )",
            "(pkill -f worker)",
            "if pkill -f worker; then echo done; fi",
            'git add -A; pkill -f "worker"',
        ],
    )
    def test_blocks_indirect_or_executable_matches(self, command: str) -> None:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert "パターン一致によるプロセス終了" in _denial_reason(result)

    @pytest.mark.parametrize(
        "command",
        [
            "grep -n -E 'a|pkill|Stop' \"$f\" | head -30",
            'grep -e pkill "$f"',
            'grep -e pkill "$(pwd)/log"',
            'echo pkill "$(date)"',
            'echo killall "`date`"',
            "echo \"$(printf '%s' x)\" pkill",
            'grep -e killall <(printf "%s\\n" x)',
            'echo pkill "$(printf \'%s\' "$(date)")"',
            "atk wi grep -e pkill",
            "echo pkill",
            "echo killall",
            "gh issue list --search pkill",
            "gh issue list --search 'pkill|killall' --limit \"$n\"",
            'printf "%s\\n" pkill "$HOME"',
            "x=pkill",
            "echo ok; echo pkill",
            "rg 'pkill x' docs",
            "atk wi grep 'pkill -f'",
            "gh issue create --title 'pkill -f xを止めない'",
            "pkill -P $!",
            "pkill -P $$ -f x",
            "pkill -P $SP; $R cleanup",
            'pkill -TERM -P "$pid"; wait',
            "pkill -P 1234 -f worker",
            "pkill --help",
            "echo 'pkill x'",
            "grep -rn 'pkill -f foo' .",
            "rg -n 'pkill x' docs | head -5; git status",
            "rg -n 'pkill x' docs | sed -n '1,5p'",
            'cd /a && grep -rn "pkill -f foo" . | sort | uniq -c',
            "git commit -m '誤ってpkill -f xを止める不具合を修正'",
            "git -C /tmp commit -m x -m 'pkill -f x'",
            "git tag -a v1 -m 'killall x'",
            "git commit -m \"件名\n\n本文\"; cat <<'EOF'\npkill -f worker\nEOF",
            "git commit -m \"$(cat <<'EOF'\npkill -f worker\nEOF\n)\"",
            "ssh h '\ncat > f.md <<\"EOF\"\npkill -f x を使わない\nEOF\n'",
            "bash -c '\ncat > f.md <<\"EOF\"\npkill -f x を使わない\nEOF\n'",
            "bash -lc 'cd /a &&\ncat > f.md <<\"EOF\"\npkill -f x を使わない\nEOF\n'",
            "timeout 60 ssh h '\ncat > f.md <<\"EOF\"\npkill -f x\nEOF\n'",
            "sed -i 's/^x=.*/x=[\"pkill x\"]/' a.py",
            "python3 -c 'print(\"pkill x\")'",
            "cat > a.py <<'E'\nX = 'pkill -f x'\nE\npython3 a.py",
            "cat > a.md <<'E'\npkill -f x\nE\nbash build.sh",
            "cat > a.sh <<E\nsleep 9 & P=\\$!\npkill -P \\$P\nE\nbash a.sh",
            "ssh h 'grep pkill log'",
            "rg pkill docs; $R cleanup",
            "for f in a b; do grep -n 'pkill -f' $f; done",
            "x=(pkill killall); git status",
            "python3 x.py --name pkill",
            "uv run pytest -k pkill",
            "sed -n '/pkill/p' f",
            "python3 -c \"import subprocess; subprocess.run(['rg', 'pkill', 'docs'])\"",
            "python3 -c \"import os; os.system('grep -n pkill docs')\"",
        ],
    )
    def test_data_arguments_are_allowed(self, command: str) -> None:
        assert _check_bash_process_kill_by_pattern(command) is None

    @pytest.mark.parametrize(
        "command",
        [
            "pkill -f x",
            "pkill -P 1 x",
            "pkill -P $SP $(pkill x)",
            "pkill -P $SP; pkill x",
            "pkill -P $(pgrep x)",
            'pkill -P "$(pgrep x)"',
            "pkill --help x",
            "killall -P 1234",
            "sh -c 'pkill -P 1234; pkill x'",
            "/usr/bin/killall x",
            "sudo pkill -f x",
            "xargs pkill",
            "sh -c 'pkill -f x'",
            "eval pkill -f x",
            "docker exec c pkill -f x",
            "docker run --rm img killall x",
            "kubectl exec pod -- pkill x",
            "npm exec -- pkill x",
            "uv run pkill x",
            "mise exec -- pkill x",
            "npx pkill",
            "echo $(pkill -f x)",
            "echo `pkill -f x`",
            'echo pkill "$(date)" "$(killall x)"',
            'echo pkill "$(printf \'%s\' "$(killall x)")"',
            "$(echo pkill) -f x",
            "x=pkill; $x -f y",
            "x=pkill\n$x -f y",
            "'pkill -f x'",
            "echo 'pkill -f x' | sh",
            "echo 'pkill -f x' | (bash)",
            "echo 'pkill -f x' | tee r.sh; ./r.sh",
            "echo 'pkill -f x' | at now",
            "gh codespace ssh -- 'pkill -f x'",
            "echo 'pkill -f x' | sudo bash -s",
            "echo 'pkill -f x' | xargs -I{} sh -c {}",
            "echo 'pkill -f x' | ssh h",
            "printf 'pkill -f x' > r.sh; ./r.sh",
            "echo 'pkill -f x' | tee r.sh; bash r.sh",
            "echo 'pkill -f x' | source /dev/stdin",
            "echo 'pkill -f x' | while read -r l; do $l; done",
            "rg --pre 'pkill -f x' needle .",
            "echo \"$(sh -c 'pkill -f x')\"",
            "find . -exec grep 'pkill -f x' {} +",
            "tmux send-keys 'pkill -f x' Enter",
            "ssh host pkill -f x",
            "FOO=1 pkill -f x",
            "{ pkill -f x; }",
            "case $a in b) pkill -f x;; esac",
            "if { true; } then pkill -f x; fi",
            'git commit -m "$(pkill -f x)"',
            "git -c core.pager='pkill -f x' log",
            "git -c alias.x='!pkill -f x' x",
            "ssh h '\npkill -f x'",
            "bash -c '\ncat <<\"E\"\na\nE\npkill -f x'",
            "ssh h 'cat <<E\n$(pkill -f x)\nE'",
            "bash -c 'cat <<E\n$(pkill -f x)\nE'",
            "ssh h 'bash <<\"E\"\npkill -f x\nE'",
            "ssh h 'sudo bash -s <<\"E\"\npkill -f x\nE'",
            "bash -c 'ssh h <<\"E\"\npkill -f x\nE'",
            "bash -c 'cat <<\"E\" | sh\npkill -f x\nE'",
            'ssh h \'python3 - <<"E"\nimport os; os.system("pkill -f x")\nE\'',
            "bash -c 'cat > r.sh <<\"E\"\npkill -f x\nE\nbash r.sh'",
            "cat > r.sh <<'E'\npkill -f x\nE\nbash r.sh",
            "bash <<'E'\npkill -f x\nE",
            "ssh h <<'E'\npkill -f x\nE",
            "python3 - <<'E'\nimport os; os.system('pkill -f x')\nE",
            "for i in 1 2; do pkill -f x; done",
            "while true\ndo\npkill -f x\ndone",
            "stop() { pkill -f x; }; stop",
            "x=(a b); pkill -f x",
            "x='pkill -f y'; eval \"$x\"",
            "python3 -c \"import os; os.system('cd /x; pkill -f x')\"",
            "python3 -c \"import os; os.system('sudo pkill -f x')\"",
            "python3 -c \"import os; os.system('true && pkill -f x')\"",
            "python3 -c \"import subprocess; subprocess.run(['sudo', 'pkill', 'x'])\"",
            "python3 -c \"import subprocess; subprocess.run(args=['pkill', 'x'])\"",
            "python3 -c \"import os; os.system('''pkill x''')\"",
            "node -e \"require('child_process').execSync('sudo pkill x')\"",
        ],
    )
    def test_executable_positions_are_blocked(self, command: str) -> None:
        reason = _check_bash_process_kill_by_pattern(command)
        assert reason is not None
        assert "パターン一致によるプロセス終了" in reason


class TestBashSelfMatchingPgrep:
    @pytest.mark.parametrize(
        "command",
        [
            "timeout -k 5 600 bash -c 'while pgrep -f worker; do sleep 1; done'",
            "timeout --foreground 600 bash -c 'while pgrep -f worker; do sleep 1; done'",
            "timeout -s KILL 60 bash -c 'while pgrep -f worker; do sleep 1; done'",
            "sudo -u a bash -c 'while pgrep -f worker; do sleep 1; done'",
            "until ! timeout -k 1 5 pgrep -f worker; do sleep 1; done",
            "until ! sudo -n pgrep -f worker; do sleep 1; done",
        ],
    )
    def test_search_behind_a_prefix_with_options_is_warned(self, command: str) -> None:
        assert _check_bash_self_matching_pgrep(command)

    @pytest.mark.parametrize(
        "command",
        [
            'until ! pgrep -f "pytest -q -p no:cacheprovider retired_terms" > /dev/null; do sleep 10; done',
            'until ! kill -0 $(pgrep -f "pytest -q retired_terms" | head -1); do sleep 10; done',
            "while pgrep -f worker >/dev/null; do sleep 1; done",
            "while true; do sleep 1; until ! pgrep -u aki -f worker; do sleep 1; done; done",
            "kill $(pgrep --full -- worker)",
            "pgrep -f worker | xargs kill",
            "timeout 600 bash -c 'while pgrep -f worker; do sleep 5; done'",
            'timeout 60 sh -c "until ! pgrep -f worker; do sleep 1; done"',
            "(while pgrep -f worker; do sleep 1; done) && echo ok",
            "sudo kill $(pgrep -f worker)",
            "pgrep -f worker | head -1 | xargs kill",
            "for p in $(pgrep -f worker); do kill $p; done",
            "pgrep -f worker | while read -r p; do kill $p; done",
            'pids="$(pgrep -f worker)"; kill $pids',
        ],
    )
    def test_warns(self, command: str):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert "deny" not in result.stdout
        reason = _additional_context(result)
        assert "`pgrep -f`のパターンがこのコマンド自身の本文に一致する" in reason
        assert "`[p]ytest`" in reason

    @pytest.mark.parametrize(
        "command",
        [
            "pgrep -f '[p]ytest -q'",
            "pgrep -f pytest",
            "pgrep -af 'codex exec' | head",
            "bash -c 'pgrep -af worker'",
            "pgrep -af worker; kill 12345",
            "pgrep -af worker; jobs -p | xargs kill",
            "while read -r line; do pgrep -af worker; done < list.txt",
            "until ! pgrep -f '[r]etired_terms' > /dev/null; do sleep 10; done",
            "pgrep pytest",
            "kill -0 12345",
            "rg -n -F 'pgrep -f' -- notes.md",
            "pgrep -fx 'sleep 100'",
            "pgrep -x -f 'sleep 100'",
            "pgrep -fv worker",
            "pgrep -f '[[:alpha:]]x'",
            'pgrep -f "it\'s"',
        ],
    )
    def test_allows(self, command: str):
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}})
        assert "`pgrep -f`のパターン" not in result.stdout + result.stderr

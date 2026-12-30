import json
import os
import re
import subprocess

import pytest

from agent_toolkit._hooks.pretooluse import shell_checks
from agent_toolkit._hooks.pretooluse.shell_checks_process import (
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
)
from agent_toolkit._testing.helpers import auto_message_opening_attributes
from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _denial_reason
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract


class TestBashProcessKillByPattern:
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
            "echo $(pkill -f worker)",
            "echo $( pkill -f worker )",
            'rg "$(pkill -f worker)" .',
            "echo ok\npkill -f worker",
            "echo <( pkill -f worker )",
            "(pkill -f worker)",
            "if pkill -f worker; then echo done; fi",
            'git add -A; pkill -f "worker"',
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
            "sh -c 'pkill -f x'",
            "eval pkill -f x",
            "uv run pkill x",
            "echo $(pkill -f x)",
            "echo `pkill -f x`",
            'echo pkill "$(date)" "$(killall x)"',
            'echo pkill "$(printf \'%s\' "$(killall x)")"',
            "x=pkill; $x -f y",
            "x=pkill\n$x -f y",
            "echo \"$(sh -c 'pkill -f x')\"",
            "ssh host pkill -f x",
            "FOO=1 pkill -f x",
            "{ pkill -f x; }",
            "case $a in b) pkill -f x;; esac",
            "if { true; } then pkill -f x; fi",
            'git commit -m "$(pkill -f x)"',
            "ssh h '\npkill -f x'",
            "bash -c '\ncat <<\"E\"\na\nE\npkill -f x'",
            "ssh h 'cat <<E\n$(pkill -f x)\nE'",
            "bash -c 'cat <<E\n$(pkill -f x)\nE'",
            "ssh h 'bash <<\"E\"\npkill -f x\nE'",
            "ssh h 'sudo bash -s <<\"E\"\npkill -f x\nE'",
            "bash -c 'ssh h <<\"E\"\npkill -f x\nE'",
            "bash -c 'cat <<\"E\" | sh\npkill -f x\nE'",
            "bash <<'E'\npkill -f x\nE",
            "ssh h <<'E'\npkill -f x\nE",
            "for i in 1 2; do pkill -f x; done",
            "while true\ndo\npkill -f x\ndone",
            "stop() { pkill -f x; }; stop",
            "x=(a b); pkill -f x",
            "x='pkill -f y'; eval \"$x\"",
            "xargs /usr/bin/pkill -f worker",
            "find . -exec /usr/bin/pkill -f worker \\;",
            "cat /tmp/pkill/output.log; killall worker",
            "cat /tmp/pkill/output.log $(pkill worker)",
            "sudo pkill worker",
            "timeout 5 killall worker",
            "sh -c 'pkill worker'",
            "cat pkill.log | xargs killall",
            "xargs -0 pkill",
            "xargs -I {} pkill {}",
            "xargs -n1 timeout 5 pkill",
            "xargs -r sudo pkill",
            "xargs -r -n1 pkill -f x",
            "find . -execdir pkill x {} \\;",
            "sudo -u a pkill x",
            "timeout -k 5 9 pkill x",
            "nohup pkill x &",
            "ssh -p 22 h pkill x",
            "ssh -o A=b u@h -- pkill x",
            "ssh h bash -s <<'E'\npkill -f x\nE",
        ],
    )
    def test_command_named_kill_by_pattern_is_blocked(self, command: str) -> None:
        reason = _check_bash_process_kill_by_pattern(command)
        assert reason is not None
        assert "パターン一致によるプロセス終了" in reason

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
            "bash x.sh 'process_kill|pkill.*遮断'",
            "cat > a.md <<'E'\nsudo pkill -f x\nE\natk wi add --body-file=a.md",
            'cat > t.py <<\'E\'\nC = ["pkill -f x", "echo $(pkill x)"]\nE\nuv run python t.py',
            "find . -name pkill",
            "find . -name '*.py' -print0 | xargs -0 grep -n killall",
            "xargs -r grep -e killall",
            "xargs -a pkill cat",
            "xargs grep pkill",
            "ssh h ls pkill",
        ],
    )
    def test_word_written_as_data_is_allowed(self, command: str) -> None:
        assert _check_bash_process_kill_by_pattern(command) is None

    @pytest.mark.parametrize(
        "command",
        [
            "$(echo pkill) -f worker",
            'git grep "$(echo pkill)"',
            "git grep --open-files-in-pager='pkill -f worker' needle",
            "/usr/bin/env pkill -f worker",
            "docker exec c pkill -f x",
            "docker run --rm img killall x",
            "kubectl exec pod -- pkill x",
            "npm exec -- pkill x",
            "mise exec -- pkill x",
            "npx pkill",
            "$(echo pkill) -f x",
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
            "find . -exec grep 'pkill -f x' {} +",
            "tmux send-keys 'pkill -f x' Enter",
            "git -c core.pager='pkill -f x' log",
            "git -c alias.x='!pkill -f x' x",
            'ssh h \'python3 - <<"E"\nimport os; os.system("pkill -f x")\nE\'',
            "bash -c 'cat > r.sh <<\"E\"\npkill -f x\nE\nbash r.sh'",
            "cat > r.sh <<'E'\npkill -f x\nE\nbash r.sh",
            "python3 - <<'E'\nimport os; os.system('pkill -f x')\nE",
            "python3 -c \"import os; os.system('cd /x; pkill -f x')\"",
            "python3 -c \"import os; os.system('sudo pkill -f x')\"",
            "python3 -c \"import os; os.system('true && pkill -f x')\"",
            "python3 -c \"import subprocess; subprocess.run(['sudo', 'pkill', 'x'])\"",
            "python3 -c \"import subprocess; subprocess.run(args=['pkill', 'x'])\"",
            "python3 -c \"import os; os.system('''pkill x''')\"",
            "node -e \"require('child_process').execSync('sudo pkill x')\"",
            "/usr/bin/env /usr/bin/pkill -f worker",
            "python3 -c 'import os; os.system(\"pkill worker\")'",
            "docker exec worker pkill -f app",
            "mise exec -- pkill -f worker",
            "npm exec -- killall worker",
            "rg --pre pkill needle /tmp/worker.log",
            "sed -e '1e pkill worker' /tmp/worker.log",
            "awk 'BEGIN{system(\"pkill worker\")}'",
            "setsid pkill x",
            "nice -n 5 pkill x",
            "trap 'pkill x' EXIT",
        ],
    )
    def test_kill_reached_only_by_guessing_is_not_read(self, command: str) -> None:
        assert _check_bash_process_kill_by_pattern(command) is None

    @pytest.mark.parametrize("codex", [False, True])
    def test_hook_denies_with_the_way_to_stop_own_process(self, codex: bool) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": "pkill -f worker"}, **({"turn_id": "t"} if codex else {})}
        reason = _denial_reason(_run(payload))
        assert auto_message_opening_attributes(reason)["source"] == "pretooluse"
        assert "`kill <PID>`" in reason

    @pytest.mark.parametrize("command", ["kill 12345", "echo killall-report", "rg -n pkill docs"])
    def test_hook_lets_other_commands_run(self, command: str) -> None:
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


class TestBashIgnoredErrexit:
    @pytest.mark.parametrize(
        "command",
        [
            "set -e; false\necho x",
            "cd /x && set -euo pipefail\na\nb",
            "(set -e; false; echo x)",
            "set -o errexit; a | b; c",
            "set -e\nfoo > out 2>&1\nbar",
            "set -e\nfor f in x; do a; b; done",
            "set -eo pipefail; a; b",
            "set -u -o errexit; a; b",
            "set -e; if a; then b; fi; c",
            "set -e; if a; then b; else c; d; fi",
        ],
    )
    def test_is_told_before_the_first_run_of_each_actor(self, command: str) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "errexit"}
        assert "`set -e`は、`Bash`ツールでは無視される" in _denial_reason(_run(payload))
        assert "deny" not in _run(payload).stdout
        assert "`set -e`は、`Bash`ツールでは無視される" in _denial_reason(_run({**payload, "agent_id": "child"}))

    @pytest.mark.parametrize(
        "command",
        [
            "bash -c 'set -e; false; echo x'",
            "bash <<'EOF'\nset -e\na\nb\nEOF",
            "cat > a.sh <<'EOF'\nset -e\na\nb\nEOF\nbash a.sh",
            "set -e; a && b && c",
            "set -e; a",
            "set -u; a; b",
            "set +e; a; b",
            "echo set -e; a; b",
            "a; b; set -e",
            "set -- -e foo; echo $1; echo done",
            "set -- -o errexit; echo $1; echo done",
            "set - -e; a; b",
            "set foo -e; a; b",
            "set -e; if test -f x; then echo ok; fi",
            "set -e\nif a\nthen b\nelif c; then d\nelse e\nfi",
        ],
    )
    def test_commands_that_do_not_rely_on_it_run(self, command: str) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "errexit"}
        assert "deny" not in _run(payload).stdout

    def test_other_shells_are_not_stopped(self) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": "set -e; a; b"}, "session_id": "errexit", "turn_id": "t"}
        assert "deny" not in _run(payload).stdout


_NEWEST = "$(ls -t /tmp/claude-1000/p/s/tasks/*.output | head -1)"


class TestBashWaitsOnNewestOutput:
    @pytest.mark.parametrize(
        "command",
        [
            f'O={_NEWEST}; for i in $(seq 58); do grep -q "exited with code" $O && break; sleep 10; done; tail -5 $O',
            f'until grep -q "exited with code" "{_NEWEST}"; do sleep 10; done',
            f'O={_NEWEST}; while ! [ -s "$O" ]; do sleep 5; done',
            f'while true; do O={_NEWEST}; grep -q done "$O" && break; sleep 5; done',
            "D=/tmp/c/tasks; O=$(ls -1t $D/*.output 2>/dev/null | head -n 1); until grep -q done $O; do sleep 5; done",
            f"timeout 600 bash -c 'O={_NEWEST}; until grep -q done $O; do sleep 5; done'",
            f"for f in {_NEWEST}; do until grep -q done $f; do sleep 5; done; done",
            "O=$(ls -tr /tmp/c/tasks/*.output | tail -1); until grep -q done $O; do sleep 5; done",
        ],
    )
    def test_is_stopped_once_before_the_wait_starts(self, command: str) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "newest"}
        reason = _denial_reason(_run(payload))
        assert "このコマンド自身の出力が選ばれ" in reason and "起動の結果に出たパス" in reason
        assert "deny" not in _run(payload).stdout
        assert "このコマンド自身の出力が選ばれ" in _denial_reason(_run({**payload, "agent_id": "child"}))

    @pytest.mark.parametrize(
        "command",
        [
            f"tail -5 {_NEWEST}",
            f"O={_NEWEST}; sleep 5; cat $O",
            f"O={_NEWEST}; tail $O; until curl -sf localhost; do sleep 1; done",
            f"O={_NEWEST}; O=/tmp/c/tasks/b1.output; until grep -q done $O; do sleep 5; done",
            'for i in $(seq 58); do grep -q "exited with code" /tmp/c/tasks/b1.output && break; sleep 10; done',
            "O=$(ls -t /tmp/c/tasks/*.output | sed -n 2p); until grep -q done $O; do sleep 5; done",
            "O=$(ls -t logs/*.output | head -1); until grep -q done $O; do sleep 5; done",
        ],
    )
    def test_allows(self, command: str) -> None:
        result = _run({"tool_name": "Bash", "tool_input": {"command": command}, "session_id": "newest"})
        assert "このコマンド自身の出力が選ばれ" not in result.stdout + result.stderr

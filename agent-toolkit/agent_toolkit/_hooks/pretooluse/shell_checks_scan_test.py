import pathlib

import pytest

from agent_toolkit._testing.pretooluse_support import _run
from agent_toolkit._testing.shell_checks_support import _denial_reason

_HOME_TEXT = "ホームディレクトリやディスク（`/`）の全体の再帰走査"
_RECORDS_TEXT = "全部の会話の記録を読む走査"


def _python(body: str) -> str:
    return f"python3 - <<'EOF'\n{body}\nEOF"


def _payload(command: str) -> dict:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command.replace("<ホーム>", pathlib.Path.home().as_posix())},
        "session_id": "whole-scan",
    }


@pytest.mark.parametrize(
    ("command", "expected", "guide"),
    [
        ("find ~ -maxdepth 7 -name '*da8d668a*'", _HOME_TEXT, "atk info"),
        ('find -L "$HOME" -type f', _HOME_TEXT, "atk info"),
        ("timeout 100 rg -l word <ホーム>/ | head", _HOME_TEXT, "atk info"),
        ("cd /x && grep -rn word ~/*", _HOME_TEXT, "atk info"),
        ("bash -c 'find ~ -name state.db'", _HOME_TEXT, "atk info"),
        ("find / -name 20270101-084149-381.md 2>/dev/null", _HOME_TEXT, "atk wi show"),
        ("timeout 120 find / -xdev -name '*.png' | head", _HOME_TEXT, "atk wi attachments"),
        ("find / -not -path '/proc/*' -name x", _HOME_TEXT, "atk info"),
        ("find /* -maxdepth 6 -name x", _HOME_TEXT, "atk info"),
        ("cd / && find . -name x", _HOME_TEXT, "atk info"),
        ("find ${HOME} -name x", _HOME_TEXT, "atk info"),
        ('H=$HOME; find "$H" -name x', _HOME_TEXT, "atk info"),
        ("cd ~ && find -name x", _HOME_TEXT, "atk info"),
        (
            _python("import glob,os\nglob.glob(os.path.expanduser('~/**/agents-runner/state.db'), recursive=True)"),
            _HOME_TEXT,
            "atk info",
        ),
        ("python3 -c 'from pathlib import Path; print(list(Path.home().rglob(\"state.db\")))'", _HOME_TEXT, "atk info"),
        ("rg -l 'a|b' ~/.claude/projects ~/.codex/sessions", _RECORDS_TEXT, "--scan-all"),
        ("grep -rl word ~/.claude/projects --include='*.jsonl' ~/.gemini", _RECORDS_TEXT, "--scan-all"),
        (
            "for k in a b; do rg -l --no-ignore --hidden -g '*.jsonl' \"$k\" ~/.claude/projects ~/.codex/sessions; done",
            _RECORDS_TEXT,
            "--scan-all",
        ),
        ("grep -l word ~/.claude/projects/*/*.jsonl", _RECORDS_TEXT, "--scan-all"),
        ('D=~/.codex/sessions; grep -R word "$D"', _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -name '*.jsonl' | xargs grep -l word", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f -exec grep -l word {} +", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | sort | xargs -n 50 grep -l word", _RECORDS_TEXT, "--scan-all"),
        ('find ~/.claude/projects -type f | while read -r f; do grep -l word "$f"; done', _RECORDS_TEXT, "--scan-all"),
        ("grep -l word $(find ~/.codex/sessions -type f)", _RECORDS_TEXT, "--scan-all"),
        ('for f in $(find ~/.codex/sessions -type f | sort); do grep word "$f"; done', _RECORDS_TEXT, "--scan-all"),
        (
            "find ~/.claude/projects -type f | python3 -c 'import sys; [open(p.strip()).read() for p in sys.stdin]'",
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            "grep w $(find ~/.codex/sessions -type f -printf '%T@ %p\\n' | sort -n | awk '{print $2}')",
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            "for f in $(find ~/.codex/sessions -printf '%s %p\\n' | awk '{print $2}'); do grep w \"$f\"; done",
            _RECORDS_TEXT,
            "--scan-all",
        ),
        ("find ~/.codex/sessions -type f > /tmp/l; xargs grep w < /tmp/l", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f > /tmp/l; cat /tmp/l | xargs grep w", _RECORDS_TEXT, "--scan-all"),
        (
            'find ~/.codex/sessions -type f > /tmp/l; while read -r f; do grep w "$f"; done < /tmp/l',
            _RECORDS_TEXT,
            "--scan-all",
        ),
        ("find ~/.codex/sessions -type f > /tmp/l; grep w $(cat /tmp/l)", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | xargs sh -c 'cat \"$@\"'", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | parallel grep w", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | xargs grep -l w | head -3", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | tail -n +2 | xargs grep -l w", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | python3 scan.py", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | awk '{while((getline l < $0)>0) n++} END {print n}'", _RECORDS_TEXT, "--scan-all"),
        ("find ~/.codex/sessions -type f | tar -cf /tmp/a.tar -T -", _RECORDS_TEXT, "--scan-all"),
        ("grep -l w $(find ~/.codex/sessions -type f) | head", _RECORDS_TEXT, "--scan-all"),
        ("grep -l w $(find ~/.codex/sessions -type f) | sort | head -20", _RECORDS_TEXT, "--scan-all"),
        ("grep -h w $(find ~/.codex/sessions -name '*.jsonl') | wc -l", _RECORDS_TEXT, "--scan-all"),
        ('for f in $(find ~/.codex/sessions -type f); do grep w "$f"; done | head', _RECORDS_TEXT, "--scan-all"),
        ('for f in $(find ~/.codex/sessions -type f | sort); do grep w "$f"; done | tail -5', _RECORDS_TEXT, "--scan-all"),
        ("x=$(grep -l w $(find ~/.codex/sessions -type f) | head)", _RECORDS_TEXT, "--scan-all"),
        ("find ~ -type f -printf '%s\\n' | awk '{s+=$1} END {print s}'", _HOME_TEXT, "atk info"),
        ('D="$HOME/.claude/projects"; grep -r word "$D"', _RECORDS_TEXT, "--scan-all"),
        ("D=$HOME/.codex/sessions; rg word $D", _RECORDS_TEXT, "--scan-all"),
        ('rg word "${HOME}/.claude/projects"', _RECORDS_TEXT, "--scan-all"),
        ("cd ~/.claude/projects && rg -l word", _RECORDS_TEXT, "--scan-all"),
        ("cd ~/.claude/projects && timeout 100 grep -rl --include=*.jsonl 'word' .", _RECORDS_TEXT, "--scan-all"),
        ("cd ~/.claude && cd projects; grep -l word */*.jsonl", _RECORDS_TEXT, "--scan-all"),
        (
            'cd ~/.claude/projects; for p in a b; do timeout 100 rg -l --no-ignore --hidden -F "$p" .; done',
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            "cd ~/.claude/projects && " + _python("import pathlib\nlist(pathlib.Path('.').rglob('*.jsonl'))"),
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            "cd ~/.claude/projects && " + _python("from pathlib import Path\nlist(Path().glob('*/*.jsonl'))"),
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            _python(
                "import glob, os\nh = os.path.expanduser('~')\n"
                "files = glob.glob(h+'/.claude/projects/**/*.jsonl', recursive=True)\nprint(len(files))"
            ),
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            _python("import glob, os\nfor f in glob.glob(os.path.expanduser('~/.claude/projects/*/*.jsonl')): open(f).read()"),
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            _python("import os\nfor d in ['~/.gemini', '~/.codex/sessions']:\n    list(os.walk(os.path.expanduser(d)))"),
            _RECORDS_TEXT,
            "--scan-all",
        ),
        (
            _python("import pathlib\nroot = pathlib.Path.home() / '.codex' / 'sessions'\nlist(root.rglob('*.jsonl'))"),
            _RECORDS_TEXT,
            "--scan-all",
        ),
    ],
)
def test_whole_scan_is_stopped_once_for_each_actor(command: str, expected: str, guide: str) -> None:
    reason = _denial_reason(_run(_payload(command)))
    assert expected in reason and guide in reason
    assert "deny" not in _run(_payload(command)).stdout
    assert expected in _denial_reason(_run({**_payload(command), "agent_id": "child"}))


@pytest.mark.parametrize(
    "command",
    [
        "rg -n '~/.claude/projects' docs",
        "grep -rn -e '~/.codex/sessions' .",
        "echo 'find ~ -name x'",
        "git log --grep='grep -r word ~/.claude/projects'",
        "cat > note.md <<'EOF'\nfind ~ -name x\nEOF",
        "rg word ~/dotfiles ~/.config/agent-toolkit",
        "rg word ~/.codex/sessions/2026/12/30",
        "grep -r word ~/.claude/projects/-home-user-dotfiles",
        "grep -l word ~/.claude/projects/*/0228576d*.jsonl",
        "rg word ~/.claude/projects -g '*dotfiles*/**'",
        "find ~/.claude/projects -name '0228576d*'",
        "find ~/.claude/projects -name '*.jsonl' -mmin -60 | xargs rg word",
        "find ~/.codex/archived_sessions ~/.codex/sessions -type f -printf '%TY-%Tm-%Td %s\\n'"
        " | awk '{s[$1]+=$2} END {for (d in s) print d, s[d]}' | sort | tail -20",
        "find ~/.claude/projects -type f -ls",
        'echo "$(find ~/.codex/sessions -type f | wc -l)" | cat',
        "(find ~/.codex/sessions -type f | sort) | head -1",
        "ls -t ~/.claude/projects/*/*.jsonl | tail -1 | xargs ls -la; find ~/.codex/sessions -name '*.jsonl' | sort | head -1",
        "ls -d ~/.claude/projects | xargs du -sh; find ~/.claude/projects ~/.codex/sessions -name '*.jsonl' | wc -l",
        "find ~/.codex/sessions -type f | wc -l; git ls-files | xargs grep -l foo",
        "x=$(find ~/.codex/sessions -type f -printf '%T@ %p\\n' | sort -n | tail -1); echo $x",
        "find ~/.codex/sessions -type f -printf '%s\\n' > /tmp/s; sort -n /tmp/s | tail",
        "s=$(find ~/.codex/sessions -type f -printf '%s\\n' | awk '{s+=$1} END {print s}'); echo $s",
        "find ~/.codex/sessions -type f > /tmp/l; wc -l /tmp/l",
        "find ~/.claude/projects -name '*.jsonl' | wc -l",
        'echo "$(find ~/.codex/sessions -type f | wc -l)"',
        "find ~/.codex/sessions -type f -printf '%s\\n' 2>/dev/null | sort -n | tail -5",
        "ls -t ~/.claude/projects/*/*.jsonl | head -20 | xargs grep -l word",
        "find ~ -maxdepth 1 -name '.*'",
        "grep word ~/.bashrc ~/*.md",
        "find . -name x",
        "find / -maxdepth 5 -name x",
        "find /etc /usr/* -name x",
        "cd /srv && find . -name x",
        "echo 'find / -name x'",
        "cat <<'EOF'\nfind / -name x\nEOF",
        "find . -name x | tr '\\n' /",
        "cd ~/dotfiles && rg word .",
        "cd ~ && cd /srv && rg word",
        "(cd ~); rg word",
        "cd ~ && git status | rg word",
        "cd ~ && rg --version",
        "cd ~/.claude/projects/-home-user-dotfiles && grep -r word .",
        "cd ~/.claude/projects; grep word ./-home-user-dotfiles/0228576d.jsonl",
        "HOME=/srv/home; find $HOME -name x",
        "find ~ -maxdepth 5 -type d -name .git",
        "find ~/.claude -name '*.md'",
        "grep -rn word ~/.claude --include='*.md'",
        "rg word ~/.codex -g '*.toml'",
        _python("from pathlib import Path\nlist(Path.home().joinpath('.claude').rglob('*.md'))"),
        _python("import glob, os\nprint(glob.glob(os.path.expanduser('~/dotfiles/**/*.py'), recursive=True))"),
        _python("import glob, os\nprint(glob.glob(os.path.expanduser('~/.claude/projects/*/0228576d.jsonl')))"),
        _python("import glob, os\nprint(glob.glob(os.path.expanduser('~/.claude/projects/*')))"),
        _python(
            "import glob, os, time\n"
            "print([f for f in glob.glob(os.path.expanduser('~/.claude/projects/*/*.jsonl'))"
            " if os.path.getmtime(f) > time.time() - 3600])"
        ),
        _python("text = \"glob.glob('~/**/x', recursive=True)\"\nprint(text)"),
        _python("import glob\nglob.glob('~/**/x'"),
    ],
)
def test_narrowed_or_quoted_targets_run(command: str) -> None:
    assert "deny" not in _run(_payload(command)).stdout

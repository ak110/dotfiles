import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_toolkit._common import plugin_environment as subject
from agent_toolkit._testing import git_bash
from agent_toolkit._testing.plugin_environment_support import user_data as _user_data
from agent_toolkit._testing.plugin_environment_support import write_plugin_root as _root

pytestmark = pytest.mark.windows


def test_session_start_persists_before_uv_and_keeps_other_hooks_and_user_path(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin with 'quote'")
    (root / "probe.py").write_text("", encoding="utf-8")
    env_file = tmp_path / "session-env"
    original = 'export OTHER_HOOK=kept\nexport PATH="other-hook:$PATH"\n'
    env_file.write_text(original, encoding="utf-8")
    environment = dict(os.environ)
    bash = shutil.which("bash", path=environment["PATH"])
    assert bash is not None
    environment.update({"PATH": "", "CLAUDE_ENV_FILE": str(env_file), "CLAUDE_PLUGIN_DATA": str(tmp_path / "data")})
    environment.update(_user_data(tmp_path / "user-data"))
    environment.pop(subject.RUNTIME_DATA_ENV, None)
    bootstrap = Path(subject.__file__).resolve().parents[2] / "scripts/launch.py"
    result = subprocess.run(
        [sys.executable, str(bootstrap), "--project", str(root), "--persist-claude-env", "probe.py"],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    saved = env_file.read_text(encoding="utf-8")
    assert result.returncode == 127
    assert saved.startswith(original)
    assert "UV_PROJECT_ENVIRONMENT" not in saved
    environment["PATH"] = "user-first::user-last"
    command = 'before=$PATH; source "$1"; printf "%s\\n%s\\n%s\\n" "$before" "$PATH" "$OTHER_HOOK"'
    # MSYSは一時領域を/tmpにもマウントするため、表記ではなくネイティブ側のパス同一性を確かめる。
    # pyfltr: allow-comment(外部制約)
    command += '; cygpath -aw "${PATH%%:*}"' if os.name == "nt" else '; printf "%s\\n" "${PATH%%:*}"'
    observed = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", command, "bash", str(env_file)],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    print(
        json.dumps(
            {
                "bootstrap_exit": result.returncode,
                "bootstrap_stderr": result.stderr,
                "environment_file": saved,
                "bash_exit": observed.returncode,
                "bash_stdout": observed.stdout,
                "bash_stderr": observed.stderr,
            },
            ensure_ascii=False,
        )
    )
    assert observed.returncode == 0, observed.stderr
    before, after, other_hook, native_scripts = observed.stdout.splitlines()
    assert Path(native_scripts) == root / "scripts"
    assert after.partition(":")[2] == "other-hook:" + before
    assert before.endswith("user-first::user-last")
    assert other_hook == "kept"


@pytest.mark.parametrize("previous_name", ["sessionstart-hook-2.sh", "sessionstart-hook-10.sh"])
def test_claude_session_start_uses_latest_exports_in_filename_order(tmp_path: Path, previous_name: str) -> None:
    environment = dict(os.environ)
    bash = shutil.which("bash", path=environment["PATH"])
    assert bash is not None
    session = tmp_path / "session"
    session.mkdir()
    previous_env = session / previous_name
    current_env = session / ("sessionstart-hook-10.sh" if previous_name.endswith("-2.sh") else "sessionstart-hook-2.sh")
    other = session / "precompact-hook-9.sh"
    other.write_text("export OTHER_EVENT=kept\n", encoding="utf-8")
    previous_env.write_text("export OTHER_HOOK=kept\n", encoding="utf-8")
    roots = [_root(tmp_path / name) for name in ("previous", "current 'root'")]
    for root in roots:
        hook = root / "agent_toolkit/_hooks/git_commit_msg.py"
        hook.parent.mkdir(parents=True)
        hook.touch()
    old, current = roots
    subject.persist_claude_environment(
        old, {"CLAUDE_ENV_FILE": str(previous_env), subject.RUNTIME_DATA_ENV: str(tmp_path / "old-data")}
    )
    previous_body = previous_env.read_bytes()
    new_data = tmp_path / "new-data"
    subject.persist_claude_environment(current, {"CLAUDE_ENV_FILE": str(current_env), subject.RUNTIME_DATA_ENV: str(new_data)})
    assert previous_env.read_bytes().startswith(previous_body)
    if previous_env.name < current_env.name:
        assert previous_env.read_bytes() == previous_body
    assert other.read_text(encoding="utf-8") == "export OTHER_EVENT=kept\n"

    combined = tmp_path / "combined.sh"
    combined.write_bytes(b"".join(path.read_bytes() for path in sorted(session.glob("sessionstart-hook-*.sh"))))
    command = 'source "$1"; printf "%s\\n" "$AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT" "$AGENT_TOOLKIT_RUNTIME_DATA" "$OTHER_HOOK"; '
    command += 'cygpath -aw "${PATH%%:*}"' if os.name == "nt" else 'printf "%s\\n" "${PATH%%:*}"'
    observed = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", command, "bash", str(combined)],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    observed_root, observed_data, other_hook, native_scripts = observed.stdout.splitlines()
    assert Path(observed_root) == current
    assert Path(observed_data) == new_data
    assert Path(native_scripts) == current / "scripts"
    assert other_hook == "kept"


@pytest.mark.parametrize("delegated", ["1", ""], ids=["delegated", "user-session"])
def test_claude_commands_without_input_end_while_stdin_stays_open(tmp_path: Path, delegated: str) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    env_file = tmp_path / "sessionstart-hook-0.sh"
    subject.persist_claude_environment(
        _root(tmp_path / "plugin"),
        {
            "CLAUDE_ENV_FILE": str(env_file),
            "AGENT_TOOLKIT_DELEGATED_SESSION": delegated,
            subject.RUNTIME_DATA_ENV: str(tmp_path / "data"),
        },
    )
    source = tmp_path / "input.txt"
    source.write_text("file\n", encoding="utf-8", newline="\n")
    script = 'source "$1"; cat; cat <<\'EOF\'\nheredoc\nEOF\nprintf "pipe\\n" | cat; cat < "$2"; echo done'
    reader, writer = os.pipe()
    try:
        observed = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", script, "bash", env_file.as_posix(), source.as_posix()],
            stdin=reader,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    finally:
        os.close(reader)
        os.close(writer)
    assert observed.returncode == 0, observed.stderr
    assert observed.stdout.splitlines() == ["heredoc", "pipe", "file", "done"]


_CLAUDE_GREP = """grep () {
    [[ "$1" != -q ]] || set -- -J1 "$@"
    ( exec -a ugrep printf '%s\\n' -G --ignore-files --hidden -I "$@" )
}
"""


_CLAUDE_FIND = """find () {
    ( exec -a bfs printf '%s\\n' -S dfs -regextype findutils-default ${1+"$@"} )
}
"""


@pytest.mark.parametrize(
    ("delegated", "definition", "command", "expected"),
    [
        ("1", _CLAUDE_GREP, "grep -r word", "-G -J2 --ignore-files --hidden -I -r word"),
        ("1", _CLAUDE_GREP, "grep -q word", "-G -J2 --ignore-files --hidden -I -J1 -q word"),
        ("1", "grep () { printf '%s\\n' --changed \"$@\"; }\n", "grep -r word", "--changed -r word"),
        ("1", "", "grep --version", "native"),
        ("", _CLAUDE_GREP, "grep -r word", "-G --ignore-files --hidden -I -r word"),
        ("1", _CLAUDE_FIND, "find / -name word", "-S dfs -j2 -regextype findutils-default / -name word"),
        ("1", "find () { printf '%s\\n' --changed \"$@\"; }\n", "find / -name word", "--changed / -name word"),
        ("", _CLAUDE_FIND, "find / -name word", "-S dfs -regextype findutils-default / -name word"),
    ],
    ids=[
        "search",
        "explicit-threads-come-later",
        "unknown-function",
        "no-function",
        "user-session",
        "find",
        "unknown-find",
        "user-session-find",
    ],
)
def test_delegated_claude_searches_with_two_threads(
    tmp_path: Path, delegated: str, definition: str, command: str, expected: str
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    env_file = tmp_path / "sessionstart-hook-0.sh"
    subject.persist_claude_environment(
        _root(tmp_path / "plugin"),
        {
            "CLAUDE_ENV_FILE": str(env_file),
            "AGENT_TOOLKIT_DELEGATED_SESSION": delegated,
            subject.RUNTIME_DATA_ENV: str(tmp_path / "data"),
        },
    )
    snapshot = tmp_path / "snapshot.sh"
    snapshot.write_text(definition, encoding="utf-8", newline="\n")
    # 会話の再開では、同じ内容が後ろの断片にも足されて2回読まれる。 pyfltr: allow-comment(外部制約)
    script = f'set -eu; source "$1"; source "$2"; source "$2"; {command}'
    observed = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", script, "bash", snapshot.as_posix(), env_file.as_posix()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert observed.returncode == 0, observed.stderr
    if expected == "native":
        assert "grep" in observed.stdout
    else:
        assert observed.stdout.split() == expected.split()


_CLAUDE_GREP_REJECTING = """grep () {
    ( set -- -G --ignore-files --hidden "$@"
      case "$*" in
        *" -P "*) shift 5; command grep -E "$@" ;;
        *) echo 'ugrep: error: exceeds complexity limits' >&2; exit 2 ;;
      esac )
}
"""


@pytest.mark.parametrize(
    ("command", "expected", "status"),
    [
        ("grep -oE '.{0,200}(試験|foo).{0,200}' \"$3\"", "前の試験の後\n", 0),
        ("cat \"$3\" | grep -oE '.{0,200}(試験|foo).{0,200}'", "前の試験の後\n", 0),
        ("cat \"$3\" | grep -o '.\\{0,200\\}試験.\\{0,200\\}'", "前の試験の後\n", 0),
        ("grep -o -e '(\\|{\\|zz' -e '.\\{0,200\\}\\(試験\\|foo\\).\\{0,200\\}' \"$3\"", "前の試験の後\n", 0),
        ("grep -oE '.{0,200}none.{0,200}' \"$3\"", "", 1),
    ],
    ids=["file", "pipe", "basic-regexp", "basic-regexp-alternatives", "no-match"],
)
def test_delegated_claude_grep_answers_patterns_rejected_as_too_complex(
    tmp_path: Path, command: str, expected: str, status: int
) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    snapshot = tmp_path / "snapshot.sh"
    snapshot.write_text(_CLAUDE_GREP_REJECTING, encoding="utf-8", newline="\n")
    adjustment = tmp_path / "adjustment.sh"
    adjustment.write_text(subject.ADJUST_SEARCH, encoding="utf-8", newline="\n")
    text = tmp_path / "text.txt"
    text.write_text("前の試験の後\n別の行\n", encoding="utf-8", newline="\n")
    observed = subprocess.run(
        [
            bash,
            "--noprofile",
            "--norc",
            "-c",
            f'source "$1"; source "$2"; source "$2"; {command}',
            "bash",
            snapshot.as_posix(),
            adjustment.as_posix(),
            text.as_posix(),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "LC_ALL": "C.UTF-8"},
        check=False,
    )
    assert (observed.stdout, git_bash.own_stderr(observed.stderr), observed.returncode) == (expected, "", status)

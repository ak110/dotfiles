import errno
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import types
import venv
from collections.abc import Callable, MutableMapping
from pathlib import Path
from typing import Any

import pytest

from agent_toolkit._common import inherited_venv
from agent_toolkit._common import plugin_environment as subject

pytestmark = pytest.mark.windows


def _hold_posix_prepare_lock(path: str, entered: Any, release: Any) -> None:
    import fcntl  # noqa: PLC0415

    with Path(path).open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        entered.set()
        assert release.wait()


def _root(directory: Path) -> Path:
    directory.mkdir()
    script = directory / subject.DEPENDENCY_SCRIPT
    script.parent.mkdir()
    script.write_text('"""依存を持たない起動部分。"""\n', encoding="utf-8")
    subject.dependency_lock(directory).write_text("lock", encoding="utf-8")
    manifest = directory / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir()
    manifest.write_text('{"version":"1.0.0"}', encoding="utf-8")
    return directory


def _user_data(directory: Path) -> dict[str, str]:
    return {
        "HOME": str(directory),
        "USERPROFILE": str(directory),
        "XDG_DATA_HOME": str(directory),
        "LOCALAPPDATA": str(directory),
    }


def _prepared(root: Path, environment: dict[str, str]) -> None:
    temporary = subject.project_environment(root, environment)
    executable = subject.python_path(temporary)
    executable.parent.mkdir(parents=True)
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o755)
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", temporary / "pyvenv.cfg")
    (temporary / "lib").symlink_to(Path(sys.prefix) / "lib", target_is_directory=True)
    subject.publish_prepared_environment(root, environment)


def test_dependency_environments_share_roots_and_ignore_non_dependency_metadata(tmp_path: Path) -> None:
    root = _root(tmp_path / "first")
    other = _root(tmp_path / "second")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    first = subject.project_environment(root, environment)
    assert first == subject.project_environment(root, environment)
    assert first == subject.project_environment(other, environment)
    script = other / subject.DEPENDENCY_SCRIPT
    script.write_text(script.read_text(encoding="utf-8") + "print('別のバージョンの起動部分')\n", encoding="utf-8")
    assert first == subject.project_environment(other, environment)
    subject.dependency_lock(root).write_text("changed lock", encoding="utf-8")
    locked = subject.project_environment(root, environment)
    assert locked != first
    (root / ".claude-plugin/plugin.json").write_text('{"version":"2.0.0"}', encoding="utf-8")
    assert subject.project_environment(root, environment) == locked
    assert not first.exists()
    assert first.is_relative_to(tmp_path / "data")


def test_environment_selection_survives_failed_architecture_query(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import platform  # noqa: PLC0415

    root = _root(tmp_path / "root")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    selected = subject.project_environment(root, environment)
    monkeypatch.setattr(platform, "_wmi", None)
    monkeypatch.setattr(platform, "_uname_cache", None)
    for name in ("PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"):
        monkeypatch.delenv(name, raising=False)
    assert subject.project_environment(root, environment) == selected


def test_prepared_environment_is_published_only_after_completion(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    temporary = subject.project_environment(root, environment)
    executable = subject.python_path(temporary)
    executable.parent.mkdir(parents=True)
    executable.write_text("", encoding="utf-8")
    assert subject.prepared_python(root, environment) is None
    published = subject.publish_prepared_environment(root, environment)
    assert subject.prepared_python(root, environment) == subject.python_path(published)
    other = _root(tmp_path / "other-plugin")
    (other / ".claude-plugin/plugin.json").write_text('{"version":"2.0.0"}', encoding="utf-8")
    subject.publish_prepared_environment(other, environment)
    sources = json.loads((published / ".agent-toolkit-sources.json").read_text(encoding="utf-8"))
    assert sources == {str(root.resolve()): "1.0.0", str(other.resolve()): "2.0.0"}


@pytest.mark.parametrize("corrupt", ["{broken", "[]"])
def test_source_metadata_warning_preserves_corruption_until_repaired(tmp_path: Path, caplog, corrupt: str) -> None:
    root = _root(tmp_path / "plugin")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    target = subject.project_environment(root, environment)
    target.mkdir(parents=True)
    metadata = target / ".agent-toolkit-sources.json"
    metadata.write_text(corrupt, encoding="utf-8")
    subject.publish_prepared_environment(root, environment)
    assert metadata.read_text(encoding="utf-8") == corrupt
    assert str(metadata) in caplog.text
    assert str(root / ".claude-plugin/plugin.json") in caplog.text
    assert "退避して削除" in caplog.text
    backup = metadata.with_suffix(".backup")
    metadata.rename(backup)
    subject.publish_prepared_environment(root, environment)
    assert backup.read_text(encoding="utf-8") == corrupt
    assert json.loads(metadata.read_text(encoding="utf-8")) == {str(root.resolve()): "1.0.0"}


@pytest.mark.parametrize("caller_pythonpath", [None, "existing"])
def test_launch_environment_leaves_callers_pythonpath(tmp_path: Path, caller_pythonpath: str | None) -> None:
    root = _root(tmp_path / "plugin")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    if caller_pythonpath is not None:
        environment["PYTHONPATH"] = caller_pythonpath
    launched = subject.launch_environment(root, environment)
    assert launched.get("PYTHONPATH") == caller_pythonpath
    assert Path(launched["UV_PROJECT_ENVIRONMENT"]).is_relative_to(tmp_path / "data" / "environments")


@pytest.mark.parametrize("caller_has_value", [False, True])
def test_key_added_to_launch_layer_returns_to_caller_value_without_restore_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller_has_value: bool
) -> None:
    original = inherited_venv.record_launch_changes

    def record_with_new_key(env: MutableMapping[str, str], caller: MutableMapping[str, str], **kwargs: Any) -> None:
        env["UV_PYTHON"] = "launch-python"
        original(env, caller, **kwargs)

    monkeypatch.setattr(inherited_venv, "record_launch_changes", record_with_new_key)
    root = _root(tmp_path / "plugin")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "data")}
    if caller_has_value:
        environment["UV_PYTHON"] = "caller-python"
    direct = subject.launch_environment(root, environment)
    assert direct["UV_PYTHON"] == "launch-python"
    inherited_venv.strip_inherited_venv(direct)
    assert direct.get("UV_PYTHON") == environment.get("UV_PYTHON")


def _copy_plugin_code(root: Path) -> None:
    source = Path(subject.__file__).resolve().parents[2]
    root.mkdir()
    shutil.copytree(source / "agent_toolkit", root / "agent_toolkit", ignore=shutil.ignore_patterns("__pycache__", "*_test.py"))
    (root / subject.DEPENDENCY_SCRIPT).parent.mkdir()
    for path in (source / subject.DEPENDENCY_SCRIPT, subject.dependency_lock(source)):
        shutil.copyfile(path, root / path.relative_to(source))


def _prepared_without_project(root: Path, environment: dict[str, str]) -> None:
    """`.pth`の行が加えるディレクトリ内の`.pth`は処理されないため、依存だけを読込先へ加えられる。
    pyfltr: allow-comment(外部制約)
    """
    target = subject.project_environment(root, environment)
    executable = subject.python_path(target)
    executable.parent.mkdir(parents=True)
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o755)
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", target / "pyvenv.cfg")
    site_packages = Path(sysconfig.get_path("purelib", vars={"base": str(target), "platbase": str(target)}))
    site_packages.mkdir(parents=True)
    (site_packages / "test-dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n", encoding="utf-8")
    subject.publish_prepared_environment(root, environment)


_CHILD_ENVIRONMENT_PROBE = """\
import json, os, pathlib, subprocess, sys
from agent_toolkit._atk import lane
from agent_toolkit._common import claude_connection, inherited_venv, module_launch, plugin_environment


root = pathlib.Path(__file__).resolve().parent
child = dict(os.environ)
inherited_venv.strip_inherited_venv(child)
options = {"env": child, "capture_output": True, "text": True, "encoding": "utf-8", "timeout": 60, "check": False}
dumped = subprocess.run([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"], **options)
key_file = pathlib.Path(sys.argv[1])
key_file.write_text("ANTHROPIC_API_KEY=probe-key\\n", encoding="utf-8")
restarts = {
    "lane": subprocess.run(lane._atk_script("--help"), **options),
    "script": subprocess.run(
        module_launch.command(root, root / "agent_toolkit/atk.py", "--help"),
        **{**options, "env": plugin_environment.launch_environment(root, child)},
    ),
    "api_key_helper": subprocess.run(claude_connection.api_key_helper(str(key_file)), shell=True, **options),
}
print(json.dumps({
    "child": json.loads(dumped.stdout),
    "restarts": {name: [r.returncode, r.stdout.strip()[-200:], r.stderr.strip()[-2000:]] for name, r in restarts.items()},
}))
"""


@pytest.mark.parametrize("caller_pythonpath", [False, True])
@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "コピーした配布物の実ランチャーと3種の内部再起動で、PYTHONPATHの有無を各1回確認する必要な境界。"
        "Windows CPU合計0.656秒と準備・回収の余裕を基準にする。"
    ),
)
def test_public_launcher_child_receives_caller_environment_and_internal_restarts_succeed(
    tmp_path: Path, caller_pythonpath: bool
) -> None:
    root = tmp_path / "plugin"
    _copy_plugin_code(root)
    scripts = Path(subject.__file__).resolve().parents[2] / "skills/atk-mode/scripts"
    shutil.copytree(scripts, root / "skills/atk-mode/scripts", ignore=shutil.ignore_patterns("__pycache__", "*_test.py"))
    (root / "probe.py").write_text(_CHILD_ENVIRONMENT_PROBE, encoding="utf-8")
    caller = dict(os.environ)
    for key in (
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        subject.RUNTIME_ENVIRONMENT_ENV,
        inherited_venv.CALLER_PROJECT_ENVIRONMENT_KEY,
        inherited_venv.LAUNCH_RESTORE_KEY,
    ):
        caller.pop(key, None)
    caller[subject.RUNTIME_DATA_ENV] = str((tmp_path / "runtime-data").resolve())
    if caller_pythonpath:
        unrelated = tmp_path / "caller-pythonpath"
        unrelated.mkdir()
        caller["PYTHONPATH"] = str(unrelated)
    _prepared_without_project(root, caller)
    launched_environment = {
        **caller,
        "PATH": str(Path(sys.executable).resolve().parent) + os.pathsep + caller.get("PATH", ""),
    }
    bootstrap = Path(subject.__file__).resolve().parents[2] / "scripts/launch.py"
    launched = subprocess.run(
        [
            sys.executable,
            str(bootstrap),
            "--project",
            str(root),
            "probe.py",
            str(tmp_path / "api-key.env"),
        ],
        cwd=tmp_path,
        env=launched_environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert launched.returncode == 0, launched.stderr
    observed = json.loads(launched.stdout)

    def normalized(environment: dict[str, str]) -> dict[str, str]:
        # Windowsの環境変数名は大文字小文字を区別せず、子の`os.environ`は大文字の名前を返す。
        # pyfltr: allow-comment(外部制約)
        return {key.upper(): value for key, value in environment.items()} if os.name == "nt" else environment

    assert normalized(observed["child"]) == normalized(caller)
    assert {name: result[0] for name, result in observed["restarts"].items()} == {
        "lane": 0,
        "script": 0,
        "api_key_helper": 0,
    }, observed["restarts"]
    assert observed["restarts"]["api_key_helper"][1] == "probe-key"


def test_launch_preserves_callers_environment_and_cli_preserves_path(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin")
    incoming = {
        **_user_data(tmp_path / "user-data"),
        "PLUGIN_DATA": str(tmp_path / "codex-data"),
        "PATH": "first::last",
        "OTHER": "keep",
    }
    before = dict(incoming)
    launched = subject.launch_environment(root, incoming)
    assert incoming == before
    assert launched["PATH"] == incoming["PATH"]
    assert launched["OTHER"] == "keep"
    assert launched["UV_PROJECT_ENVIRONMENT"] == launched[subject.RUNTIME_ENVIRONMENT_ENV]
    assert Path(launched["UV_PROJECT_ENVIRONMENT"]).is_relative_to(tmp_path / "user-data" / "agent-toolkit")
    cli = subject.cli_environment(root, incoming)
    assert cli["PATH"].endswith(incoming["PATH"])
    assert cli == subject.cli_environment(root, cli)
    assert "UV_PROJECT_ENVIRONMENT" not in cli
    assert incoming == before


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
    assert (observed.stdout, observed.stderr, observed.returncode) == (expected, "", status)


def test_bootstrap_executes_from_readonly_root_and_preserves_process_contract(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, host_environ: Callable[[], dict[str, str]]
) -> None:
    root = _root(tmp_path / "readonly-plugin")
    environment = host_environ()
    uv = shutil.which("uv", path=environment["PATH"])
    assert uv is not None
    environment["UV_PYTHON"] = sys.executable
    environment["CLAUDE_PLUGIN_DATA"] = str(tmp_path / "host-data")
    # WindowsのCreateProcessは実行ファイルのパスにMAX_PATH制約があるため、
    # テスト名を含まないフィクスチャ直下へ64桁の環境キーを持つランタイムを置く。 pyfltr: allow-comment(外部制約)
    writable_data = tmp_path_factory.mktemp("rt")
    environment.update({"XDG_DATA_HOME": str(writable_data), "LOCALAPPDATA": str(writable_data)})
    environment.pop(subject.RUNTIME_DATA_ENV, None)
    environment.pop(subject.RUNTIME_ENVIRONMENT_ENV, None)
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    _relock_offline(uv, root, environment)
    _prepared(root, environment)
    probe = root / "probe.py"
    probe.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'input': sys.stdin.read(), "
        "'environment': os.environ['UV_PROJECT_ENVIRONMENT']}, ensure_ascii=False))\n"
        "print('子の標準エラー', file=sys.stderr)\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )
    original_files = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    for path in root.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)
    bootstrap = Path(subject.__file__).resolve().parents[2] / "scripts/launch.py"
    try:
        result = subprocess.run(
            [sys.executable, str(bootstrap), "--project", str(root), "probe.py", "空 白", "--value", "literal"],
            cwd=tmp_path,
            env=environment,
            input="標準入力の本文",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        print(
            json.dumps(
                {"argv": result.args, "exit": result.returncode, "stdout": result.stdout, "stderr": result.stderr},
                ensure_ascii=False,
            )
        )
        assert result.returncode == 7, result.stderr
        observed = json.loads(result.stdout)
        assert observed["argv"] == ["空 白", "--value", "literal"]
        assert observed["cwd"] == str(tmp_path)
        assert observed["input"] == "標準入力の本文"
        assert Path(observed["environment"]).is_relative_to(writable_data)
        assert "子の標準エラー" in result.stderr
        assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == original_files
        assert not (root / ".venv").exists()
    finally:
        root.chmod(0o755)
        for path in root.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)


def _relock_offline(uv: str, root: Path, environment: dict[str, str]) -> None:
    subject.dependency_lock(root).unlink()
    script = str(root / subject.DEPENDENCY_SCRIPT)
    for arguments in (
        ["init", "--offline", "--script", script, "--python", sys.executable],
        ["lock", "--offline", "--script", script],
    ):
        completed = subprocess.run(
            [uv, *arguments],
            # uvは`--script`の設定を作業ディレクトリから探すため、ブートストラップの同期と同じく配布ルートで固定する。
            # pyfltr: allow-comment(外部制約)
            cwd=root,
            env={**environment, "UV_FROZEN": "0"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert completed.returncode == 0, completed.stderr


def test_cli_launcher_prepares_missing_environment_and_hooks_fail_fast(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, host_environ: Callable[[], dict[str, str]]
) -> None:
    root = _root(tmp_path / "updated-plugin")
    environment = host_environ()
    uv = shutil.which("uv", path=environment["PATH"])
    assert uv is not None
    environment["UV_PYTHON"] = sys.executable
    runtime = tmp_path_factory.mktemp("rt")
    environment.update({"XDG_DATA_HOME": str(runtime), "LOCALAPPDATA": str(runtime)})
    environment[subject.RUNTIME_DATA_ENV] = str(runtime)
    environment.pop(subject.RUNTIME_ENVIRONMENT_ENV, None)
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    _relock_offline(uv, root, environment)
    for name in ("atk.py", "hook.py"):
        target = root / "agent_toolkit" / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(f"print('{name}を起動した')\n", encoding="utf-8")
    assert subject.prepared_python(root, environment) is None
    bootstrap = Path(subject.__file__).resolve().parents[2] / "scripts/launch.py"

    def launch(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(bootstrap), "--project", str(root), *arguments],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )

    hook = launch("agent_toolkit/hook.py")
    assert hook.returncode == 1 and "共有依存環境が未準備" in hook.stderr
    function_hook = launch("agent_toolkit/atk.py")
    assert function_hook.returncode == 1 and "共有依存環境が未準備" in function_hook.stderr
    assert subject.prepared_python(root, environment) is None
    cli = launch("--prepare-if-missing", "agent_toolkit/atk.py")
    assert cli.returncode == 0, cli.stderr
    assert "atk.pyを起動した" in cli.stdout
    assert "共有依存環境を準備してから起動します" in cli.stderr
    assert subject.prepared_python(root, environment) is not None


def test_runtime_data_is_shared_by_hosts_and_falls_back_to_host_data(tmp_path: Path) -> None:
    shared = _user_data(tmp_path / "user-data")
    claude = subject.runtime_data({**shared, "CLAUDE_PLUGIN_DATA": str(tmp_path / "claude-data")})
    codex = subject.runtime_data({**shared, "PLUGIN_DATA": str(tmp_path / "codex-data")})
    terminal = subject.runtime_data(shared)
    assert claude == codex == terminal == (tmp_path / "user-data" / "agent-toolkit").resolve()
    blocked = tmp_path / "blocked"
    blocked.write_text("ディレクトリを作成できない位置", encoding="utf-8")
    fallback = subject.runtime_data({**_user_data(blocked), "CLAUDE_PLUGIN_DATA": str(tmp_path / "claude-data")})
    assert fallback == (tmp_path / "claude-data").resolve()
    explicit = subject.runtime_data({**shared, subject.RUNTIME_DATA_ENV: str(tmp_path / "explicit")})
    assert explicit == (tmp_path / "explicit").resolve()


@pytest.mark.parametrize("caller_setting", ["value", "empty", "unset"])
def test_session_start_hook_separates_real_uv_and_restores_child_environment(
    tmp_path: Path, host_environ: Callable[[], dict[str, str]], caller_setting: str
) -> None:
    root = _root(tmp_path / "hook-plugin")
    environment = host_environ()
    uv = shutil.which("uv", path=environment["PATH"])
    assert uv is not None
    for key in (
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
        subject.RUNTIME_ENVIRONMENT_ENV,
        inherited_venv.CALLER_PROJECT_ENVIRONMENT_KEY,
    ):
        environment.pop(key, None)
    environment.update({"UV_PYTHON": sys.executable, subject.RUNTIME_DATA_ENV: str(tmp_path / "runtime-data")})
    caller = tmp_path / "caller-environment"
    created = subprocess.run(
        [uv, "venv", "--python", sys.executable, str(caller)],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert created.returncode == 0, created.stderr
    site_packages = Path(sysconfig.get_path("purelib", vars={"base": str(caller), "platbase": str(caller)}))
    marker = site_packages / "caller_package-1.0.0.dist-info" / "METADATA"
    marker.parent.mkdir(parents=True)
    marker.write_text("Name: caller-package\nVersion: 1.0.0\n", encoding="utf-8")
    module = site_packages / "caller_package.py"
    module.write_text("VALUE = 'caller-package'\n", encoding="utf-8")
    protected_paths = (caller / "pyvenv.cfg", marker, module)
    protected = {str(path.relative_to(caller)): path.read_bytes() for path in protected_paths}
    expected = None if caller_setting == "unset" else ("" if caller_setting == "empty" else str(caller))
    expected_pythonpath = environment.get("PYTHONPATH")
    if expected is not None:
        environment["UV_PROJECT_ENVIRONMENT"] = expected
    environment["CLAUDE_ENV_FILE"] = str(tmp_path / "session-start-env.sh")
    _relock_offline(uv, root, environment)
    _prepared(root, environment)
    shutil.copyfile(Path(inherited_venv.__file__), root / "inherited_venv.py")
    probe = root / "hook_probe.py"
    probe.write_text(
        "import json, os, subprocess, sys\nimport inherited_venv\n"
        "child_environment = dict(os.environ)\n"
        "inherited_venv.strip_inherited_venv(child_environment)\n"
        "child = subprocess.run([sys.executable, '-c', "
        "\"import json, os; print(json.dumps({'caller': os.environ.get('UV_PROJECT_ENVIRONMENT'), "
        "'pythonpath': os.environ.get('PYTHONPATH')}))\"], "
        "env=child_environment, capture_output=True, text=True, check=True, timeout=5)\n"
        "print(json.dumps({'prefix': sys.prefix, 'environment': os.environ['UV_PROJECT_ENVIRONMENT'], "
        "'child': json.loads(child.stdout), 'input': sys.stdin.read()}))\n",
        encoding="utf-8",
    )
    bootstrap = Path(subject.__file__).resolve().parents[2] / "scripts/launch.py"
    launched = subprocess.run(
        [sys.executable, str(bootstrap), "--project", str(root), "--persist-claude-env", probe.name],
        cwd=tmp_path,
        env=environment,
        input='{"hook_event_name":"SessionStart"}',
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert launched.returncode == 0, launched.stderr
    observed = json.loads(launched.stdout)
    assert Path(observed["environment"]).is_relative_to(tmp_path / "runtime-data" / "environments")
    assert observed["child"] == {"caller": expected, "pythonpath": expected_pythonpath}
    assert json.loads(observed["input"]) == {"hook_event_name": "SessionStart"}
    assert {str(path.relative_to(caller)): path.read_bytes() for path in protected_paths} == protected
    assert "UV_PROJECT_ENVIRONMENT" not in Path(environment["CLAUDE_ENV_FILE"]).read_text(encoding="utf-8")
    print(json.dumps({"caller_setting": caller_setting, "hook": observed}, ensure_ascii=False))


def test_prepare_lock_reports_timeout_for_windows_lock_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_error = OSError(errno.EDEADLK, "Resource deadlock avoided")
    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda *_args: (_ for _ in ()).throw(lock_error))
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    host_os_name = os.name
    monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
    assert os.name == host_os_name
    monkeypatch.setattr(subject, "_PREPARE_LOCK_TIMEOUT", 0.0, raising=False)
    with pytest.raises(TimeoutError, match="準備のロック"), subject.prepare_lock(tmp_path / "environment"):
        pytest.fail("競合時にロックを取得してはならない")


@pytest.mark.skipif(os.name == "nt", reason="POSIXのflockを別プロセスから検証する")
def test_prepare_lock_reacquires_after_posix_holder_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing  # noqa: PLC0415
    import threading  # noqa: PLC0415

    environment = tmp_path / "environment"
    lock = environment.with_name(environment.name + ".prepare-lock")
    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    release = context.Event()
    holder = context.Process(target=_hold_posix_prepare_lock, args=(str(lock), entered, release))
    holder.start()
    waiting = threading.Event()
    acquired = threading.Event()
    failures: list[BaseException] = []

    def reacquire() -> None:
        try:
            with subject.prepare_lock(environment):
                acquired.set()
        except BaseException as error:  # pragma: no cover - 失敗時の検査用
            failures.append(error)

    original_sleep = subject.time.sleep

    def observe_wait(interval: float) -> None:
        waiting.set()
        original_sleep(interval)

    try:
        assert entered.wait()
        monkeypatch.setattr(subject.time, "sleep", observe_wait)
        contender = threading.Thread(target=reacquire)
        contender.start()
        assert waiting.wait()
        assert holder.is_alive()
        release.set()
        holder.join()
        assert holder.exitcode == 0
        contender.join()
        assert not contender.is_alive()
    finally:
        release.set()
        holder.join()
        if holder.is_alive():
            holder.terminate()
            holder.join()
    assert not failures
    assert acquired.is_set()


def test_prepare_lock_reacquires_after_windows_contention_is_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logical_time = [0.0]
    attempts = [OSError(errno.EDEADLK, "Resource deadlock avoided"), OSError(errno.EACCES, "Access is denied"), None]

    def locking(*_args: object) -> None:
        error = attempts.pop(0)
        if error is not None:
            raise error

    def sleep(interval: float) -> None:
        assert interval == subject._PREPARE_LOCK_INTERVAL
        logical_time[0] += 10.1

    fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    host_os_name = os.name
    monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
    assert os.name == host_os_name
    monkeypatch.setattr(subject.time, "monotonic", lambda: logical_time[0])
    monkeypatch.setattr(subject.time, "sleep", sleep)
    lock = tmp_path / "environment.prepare-lock"
    with lock.open("a+b") as stream:
        subject._lock_file(stream, lock)
    assert logical_time[0] > 10
    assert not attempts


@pytest.mark.parametrize(
    "windows",
    [
        pytest.param(False, marks=pytest.mark.skipif(os.name == "nt", reason="POSIXのfcntlを実行する試験である")),
        pytest.param(True),
    ],
)
def test_prepare_lock_propagates_noncontention_error_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    error = OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(subject.time, "sleep", lambda _interval: pytest.fail("非競合例外では待機しない"))
    lock = tmp_path / "environment.prepare-lock"
    if windows:
        fake_msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=lambda *_args: (_ for _ in ()).throw(error))
        monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
        host_os_name = os.name
        monkeypatch.setattr(subject, "os", types.SimpleNamespace(name="nt"))
        assert os.name == host_os_name
    else:
        import fcntl  # noqa: PLC0415

        monkeypatch.setattr(fcntl, "flock", lambda *_args: (_ for _ in ()).throw(error))
    with lock.open("a+b") as stream, pytest.raises(OSError) as caught:
        subject._lock_file(stream, lock)
    assert caught.value is error


def test_project_environment_uses_selected_python_for_warmup_key(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin")
    selected_python = tmp_path / "python"
    selected_python.write_text("", encoding="utf-8")

    expected = subject.project_environment(root, {}, python_executable=selected_python)
    assert expected == subject.project_environment(root, {}, python_executable=selected_python)
    assert expected != subject.project_environment(root, {})


def test_prepared_python_is_found_from_inside_shared_environment(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin")
    environment = dict(os.environ)
    environment[subject.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    selected = subject.project_environment(root, environment)
    venv.EnvBuilder(with_pip=False, symlinks=False).create(selected)
    python = subject.python_path(selected)
    assert not python.is_symlink()
    subject.publish_prepared_environment(root, environment)
    environment["PYTHONPATH"] = str(Path(subject.__file__).resolve().parents[2])
    result = subprocess.run(
        [
            str(python),
            "-c",
            "import os, pathlib, sys; from agent_toolkit._common import plugin_environment; "
            "print(plugin_environment.prepared_python(pathlib.Path(sys.argv[1]), os.environ))",
            str(root),
        ],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(python)
    assert subject.project_environment(root, environment, python_executable=python) == selected


def test_shared_environment_resolves_venv_creator_to_base_python(tmp_path: Path) -> None:
    root = _root(tmp_path / "plugin")
    environment = {subject.RUNTIME_DATA_ENV: str(tmp_path / "runtime")}
    home = tmp_path / "python"
    home.mkdir()
    base = home / "python.exe"
    base.touch()
    creator = tmp_path / "creator" / "Scripts" / "python.exe"
    creator.parent.mkdir(parents=True)
    creator.touch()
    (creator.parent.parent / "pyvenv.cfg").write_text(f"home = {home}\nversion_info = 3.15\n", encoding="utf-8")
    shared = subject.project_environment(root, environment, python_executable=creator)
    python = shared / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    (shared / "pyvenv.cfg").write_text(f"home = {home}\nversion = 3.15.2\nexecutable = {creator}\n", encoding="utf-8")

    assert subject.project_environment(root, environment, python_executable=python) == shared
    assert subject.project_environment(root, environment, python_executable=base) == shared


@pytest.mark.parametrize(
    ("linked", "settings", "expected"),
    [
        pytest.param(
            True,
            "version_info = 3.15",
            "python3.15",
            # Windowsのリンク作成は権限に依存し、仮想環境も複製で作られる。 pyfltr: allow-comment(外部制約)
            marks=pytest.mark.skipif(sys.platform == "win32", reason="リンク式の仮想環境はPOSIXだけで作られる"),
        ),
        (False, "version_info = 3.15", "python3.15"),
        (False, "version = 3.15.0", "python3.15"),
        (False, "version = 3.14.0\nexecutable = {home}/python3.15", "python3.15"),
        (False, "", "python"),
    ],
)
def test_base_python_selects_creating_interpreter(tmp_path: Path, linked: bool, settings: str, expected: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("python", "python3.15"):
        (home / name).write_text(name, encoding="utf-8")
    binary = tmp_path / "venv" / "bin" / "python"
    binary.parent.mkdir(parents=True)
    if linked:
        binary.symlink_to(home / "python3.15")
    else:
        binary.write_text("copy", encoding="utf-8")
    (binary.parent.parent / "pyvenv.cfg").write_text(f"home = {home}\n{settings.format(home=home)}\n", encoding="utf-8")

    assert subject.base_python(binary) == (home / expected).resolve()

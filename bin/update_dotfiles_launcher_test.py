import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Callable

import platformdirs
import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_LAUNCHER = _ROOT / "bin" / "update-dotfiles"
_BODY_COMMAND = ["native", "run", "--no-project", "--script", str(_ROOT / "libexec/update_dotfiles.py")]
_PROXY_COMMAND = [
    "native",
    "run",
    "--no-cache",
    "--quiet",
    "--no-project",
    "--script",
    str(_ROOT / "libexec/update_script_run.py"),
]
_WINDOWS_LAUNCHER = _ROOT / "bin" / "update-dotfiles.cmd"
_LINUX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="BashランチャーはLinuxで検証する")
# 更新本体を起動するuvは、前回の更新が始めたuvの全消去がキャッシュを排他する最長600秒
# （`pytools/_internal/prune_installation.py`の`_command`の時間上限）より長くロックを待つ。
# uvの既定の300秒では、全消去が長い場合に更新本体の開始前にロック待ちで失敗する。 pyfltr: allow-comment(外部制約)
_LOCK_WAIT_ASSERTION = "assert int(os.environ.get('UV_LOCK_TIMEOUT', '300')) > 600, os.environ.get('UV_LOCK_TIMEOUT')"
_UPDATE_WARNING = (
    "uvの自己更新に失敗しました。既存のuvでdotfiles更新を実行し、次回のupdate-dotfiles起動時に自己更新を再試行します。"
    "対応不要（dotfilesの更新処理は継続しました）。"
)


_LEGACY_WINDOWS_PREFIX = """@echo off
setlocal
for /f "delims=" %%A in ('cd /d "%~dp0.." ^& cd') do set SCRIPT_DIR=%%A
set "UV=%USERPROFILE%\\.local\\bin\\uv.exe"
if not exist "%UV%" (
    echo uv was not found. Install uv with the official installer. 1>&2
    exit /b 127
)
set "UV_SELF_UPDATE_FAILED=0"
if not "%AGENT_TOOLKIT_PROCESS_LOOP_SESSION%"=="1" (
    "%UV%" self update
    if errorlevel 1 set "UV_SELF_UPDATE_FAILED=1"
)
"%UV%" run --no-project --script "%SCRIPT_DIR%\\libexec\\update_dotfiles.py" %*
"""
_LOGS_WINDOWS_PREFIX = _LEGACY_WINDOWS_PREFIX.replace(
    'if not "%AGENT_TOOLKIT_PROCESS_LOOP_SESSION%"',
    'if not "%~1"=="logs" if not "%AGENT_TOOLKIT_PROCESS_LOOP_SESSION%"',
)


# test-copy-contract: 公開済み旧バッチのbyte読取位置で、更新後も終了値取得から再開する互換契約を保つ。
@pytest.mark.parametrize("prefix", [_LEGACY_WINDOWS_PREFIX, _LOGS_WINDOWS_PREFIX], ids=["legacy", "logs"])
def test_windows_replacement_resumes_at_exit_capture(prefix: str) -> None:
    resume = len(prefix.replace("\n", "\r\n").encode("cp932"))
    remainder = _WINDOWS_LAUNCHER.read_bytes()[resume:].decode("cp932")
    commands = [line for line in remainder.splitlines() if line.strip() and not line.startswith("rem ")]

    assert commands[0] == 'call set "UPDATE_DOTFILES_EXIT=%%ERRORLEVEL%%"'


def _write_fake_uv(path: pathlib.Path, name: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""#!/usr/bin/env bash
printf '\\036{name}\\000' >> "$UV_CALL_LOG"
printf '%s\\000' "$@" >> "$UV_CALL_LOG"
if [[ ( "${{STALL_STAGE:-}}" == 'uvの自己更新' && "${{1-}} ${{2-}}" == 'self update' ) ||
      ( "${{STALL_STAGE:-}}" == '管理Pythonの更新' && "${{1-}} ${{2-}} ${{3-}}" == 'python install cpython-3.15.4' ) ||
      ( "${{STALL_STAGE:-}}" == '管理Pythonの導入' && "${{1-}} ${{2-}} ${{3-}}" == 'python install 3.15' ) ]]; then sleep 60; fi
if [[ "${{1-}}" == "self" && "${{2-}}" == "update" ]]; then
    [[ -z "${{UV_SELF_UPDATE_MESSAGE-}}" ]] || printf '%s\n' "$UV_SELF_UPDATE_MESSAGE" >&2
    exit "${{UV_SELF_UPDATE_EXIT:-0}}"
fi
if [[ "$1 $2" == "python list" ]]; then
    [[ "$*" != *--only-downloads ]] || echo 'cpython-3.15.4-linux-x86_64-gnu    <download available>'
    exit 0
fi
if [[ "${{1-}} ${{2-}}" == "python install" ]]; then
    echo 'Python 3.15 is already on the latest supported patch release' >&2
    if [[ "${{STALL_UPGRADE:-0}}" == 1 && "${{3-}}" == cpython-3.15.4 ]]; then while :; do :; done; fi
    exit "${{PYTHON_UPGRADE_EXIT:-0}}"
fi
if [[ "${{1-}} ${{2-}}" == "python find" ]]; then
    if [[ -n "${{NATIVE_PYTHON:-}}" ]]; then printf '%s\n' "$NATIVE_PYTHON"; fi
    exit "${{PYTHON_FIND_EXIT:-0}}"
fi
if [[ "${{1-}}" == "run" ]]; then
    if [[ -n "${{_DOTFILES_UV_STDERR:-}}" ]]; then printf 'Installed 3 packages in 6ms\n' >&2; fi
    printf 'uv run stderr\n' >&2
    # 続行した失敗だけで本体を終えた場合の印を、本体と同じく作成する。
    [[ "${{UV_RUN_MARK:-0}}" != 1 ]] || : > "$DOTFILES_PRUNE_READY_FILE"
    exit "${{UV_RUN_EXIT:-0}}"
fi
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _make_path(tmp_path: pathlib.Path, *, with_uv: bool) -> pathlib.Path:
    path_dir = tmp_path / "path"
    path_dir.mkdir()
    for command in ("bash", "sh", "dirname", "readlink", "timeout", "sleep", "mkdir", "mktemp", "mv", "rm"):
        command_path = shutil.which(command)
        assert command_path is not None
        (path_dir / command).symlink_to(command_path)
    if with_uv:
        _write_fake_uv(path_dir / "uv", "path")
    return path_dir


@pytest.fixture(name="real_uv")
def _real_uv(host_environ: Callable[[], dict[str, str]], monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("UV_FROZEN", "1")
    monkeypatch.setenv("UV_LOCKED", "1")
    environment = host_environ()
    native_path = os.pathsep.join(part for part in environment["PATH"].split(os.pathsep) if pathlib.Path(part).name != "shims")
    uv = shutil.which("uv", path=native_path)
    assert uv is not None
    return uv


def _run_launcher(
    tmp_path: pathlib.Path,
    *,
    native_uv: bool,
    path_uv: bool,
    arguments: list[str] | None = None,
    self_update_exit: int = 0,
    run_exit: int = 0,
    process_loop: bool = False,
    self_update_message: str = "",
    installer_exit: int | None = None,
    python_upgrade_exit: int = 0,
    python_find_exit: int = 0,
    timeout_available: bool = True,
    stall_upgrade: bool = False,
    stall_stage: str = "",
    body_completed: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".local/state/agent-toolkit").mkdir(parents=True)
    if native_uv:
        _write_fake_uv(home / ".local" / "bin" / "uv", "native")
        post_apply = home / ".local/bin/dotfiles-post-apply"
        post_apply.write_text('#!/usr/bin/env bash\nprintf "%s\\0" "$@" >> "$POST_APPLY_CALL_LOG"\n', encoding="utf-8")
        post_apply.chmod(0o755)
    path_dir = _make_path(tmp_path, with_uv=path_uv)
    if not timeout_available:
        (path_dir / "timeout").unlink()
    if stall_upgrade or stall_stage:
        timeout = shutil.which("timeout")
        assert timeout is not None
        (path_dir / "timeout").unlink()
        (path_dir / "timeout").write_text(
            '#!/usr/bin/env bash\ncase "$1" in\n'
            f'  --foreground) shift 2; exec "{timeout}" --foreground .3 "$@";;\n'
            f'  --kill-after=10) shift; exec "{timeout}" --kill-after=.1 "$@";;\n'
            "  *) exit 99;;\nesac\n",
            encoding="utf-8",
        )
        (path_dir / "timeout").chmod(0o755)
    if installer_exit is not None:
        installer = path_dir / "curl"
        installer.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "${STALL_STAGE:-}" == "uvの導入" ]]; then sleep 60; fi\n'
            '[[ "${*: -1}" == https://astral.sh/uv/install.sh ]] || exit 33\n'
            f"[[ {installer_exit} == 0 ]] || exit {installer_exit}\n"
            "cat <<'INSTALLER'\n"
            'test -z "${UV_UNMANAGED_INSTALL-}" || exit 34\n'
            'printf \'\\036installer\\000%s\\000%s\\000\' "$UV_INSTALL_DIR" "$UV_NO_MODIFY_PATH" >> "$UV_CALL_LOG"\n'
            "INSTALLER\n",
            encoding="utf-8",
        )
        installer.chmod(0o755)
        cat = shutil.which("cat")
        assert cat is not None
        (path_dir / "cat").symlink_to(cat)
    call_log = tmp_path / "uv-calls"
    environment = os.environ.copy()
    environment.pop("CODEX_THREAD_ID", None)
    environment.update(
        {
            "HOME": str(home),
            "PATH": str(path_dir),
            "UV_CALL_LOG": str(call_log),
            "NATIVE_PYTHON": sys.executable,
            "UV_SELF_UPDATE_EXIT": str(self_update_exit),
            "UV_SELF_UPDATE_MESSAGE": self_update_message,
            "UV_RUN_EXIT": str(run_exit),
            "PYTHON_UPGRADE_EXIT": str(python_upgrade_exit),
            "PYTHON_FIND_EXIT": str(python_find_exit),
            "STALL_UPGRADE": "1" if stall_upgrade else "0",
            "STALL_STAGE": stall_stage,
            "POST_APPLY_CALL_LOG": str(tmp_path / "post-apply-calls"),
            "UV_RUN_MARK": "1" if body_completed else "0",
            "XDG_STATE_HOME": str(home / ".local/state"),
        }
    )
    environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", None)
    if process_loop:
        environment["AGENT_TOOLKIT_PROCESS_LOOP_SESSION"] = "1"
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(  # noqa: S603
        [bash, str(_LAUNCHER), *(arguments or [])],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if not call_log.exists():
        return result, []
    calls = [
        [argument.decode("utf-8") for argument in call.split(b"\0") if argument]
        for call in call_log.read_bytes().split(b"\x1e")
        if call
    ]
    return result, calls


@pytest.mark.parametrize("installer_exit", [0, 22])
@_LINUX_ONLY
def test_receipt_mismatch_reinstalls_at_native_location_and_preserves_run_exit(
    tmp_path: pathlib.Path, installer_exit: int
) -> None:
    message = "The current executable is at native but the standalone installer was used to install uv to old"
    result, calls = _run_launcher(
        tmp_path,
        native_uv=True,
        path_uv=True,
        self_update_exit=1,
        run_exit=23,
        self_update_message=message,
        installer_exit=installer_exit,
    )
    assert result.returncode == 23
    assert calls[0] == ["native", "self", "update"]
    assert calls[-1][0:2] == ["native", "run"]
    repaired = [row for row in calls if row[0] == "installer"]
    assert repaired == ([] if installer_exit else [["installer", str(tmp_path / "home/.local/bin"), "1"]])
    assert (_UPDATE_WARNING in result.stderr) is bool(installer_exit)
    assert (message in result.stderr) is bool(installer_exit)


@_LINUX_ONLY
def test_native_uv_updates_before_run_and_preserves_arguments(tmp_path: pathlib.Path) -> None:
    arguments = ["--force", "value with spaces"]

    result, calls = _run_launcher(
        tmp_path, native_uv=True, path_uv=True, arguments=arguments, self_update_message="info: Checking for updates..."
    )
    logs = tmp_path / "home/.local/state/agent-toolkit"
    for label, message in (
        ("uvの自己更新", "Checking for updates"),
        ("管理Pythonの更新", "latest supported patch"),
        ("更新本体の依存準備", "Installed 3 packages"),
    ):
        assert message not in result.stdout + result.stderr
        assert message in (logs / f"uv-{label}.log").read_text(encoding="utf-8")

    assert result.returncode == 0
    assert calls == [
        ["native", "self", "update"],
        ["native", "python", "list", "cpython-3.15", "--managed-python", "--no-cache", "--color", "never", "--only-downloads"],
        ["native", "python", "list", "cpython-3.15", "--managed-python", "--no-cache", "--color", "never", "--only-installed"],
        ["native", "python", "install", "cpython-3.15.4"],
        ["native", "python", "find", "--no-cache", "3.15"],
        [*_BODY_COMMAND, *arguments],
    ]
    assert (tmp_path / "post-apply-calls").read_bytes().split(b"\0") == [
        b"--prune-only-if-minimal",
        *[value.encode() for value in arguments],
        b"",
    ]


@pytest.mark.parametrize("body_completed", [True, False])
@_LINUX_ONLY
def test_continued_failures_still_reach_cleanup(tmp_path: pathlib.Path, body_completed: bool) -> None:
    result, _calls = _run_launcher(tmp_path, native_uv=True, path_uv=True, run_exit=1, body_completed=body_completed)

    assert result.returncode == 1
    assert (tmp_path / "post-apply-calls").exists() is body_completed


@pytest.mark.parametrize("run_exit", [0, 23])
@_LINUX_ONLY
def test_native_uv_update_failure_runs_and_preserves_run_exit(tmp_path: pathlib.Path, run_exit: int) -> None:
    result, calls = _run_launcher(
        tmp_path,
        native_uv=True,
        path_uv=True,
        self_update_exit=9,
        run_exit=run_exit,
    )

    assert result.returncode == run_exit
    assert calls == [
        ["native", "self", "update"],
        ["native", "python", "list", "cpython-3.15", "--managed-python", "--no-cache", "--color", "never", "--only-downloads"],
        ["native", "python", "list", "cpython-3.15", "--managed-python", "--no-cache", "--color", "never", "--only-installed"],
        ["native", "python", "install", "cpython-3.15.4"],
        ["native", "python", "find", "--no-cache", "3.15"],
        _BODY_COMMAND,
    ]
    diagnostics = [line for line in result.stderr.splitlines() if "Ctrl+C" not in line]
    detail = tmp_path / "home/.local/state/agent-toolkit/uv-uvの自己更新-failed.log"
    assert diagnostics == [f"exit=1 (詳細: {detail})", _UPDATE_WARNING, "uv run stderr"]
    assert "exit=1" in detail.read_text(encoding="utf-8")


@_LINUX_ONLY
def test_python_upgrade_failure_continues_with_existing_python(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=True, path_uv=False, python_upgrade_exit=17, run_exit=1)
    assert result.returncode == 1, result.stderr
    assert any(call[1:3] == ["python", "find"] for call in calls)
    assert any(call[1] == "run" for call in calls)
    assert not (tmp_path / "post-apply-calls").exists()


@pytest.mark.parametrize("run_exit", [0, 23])
@_LINUX_ONLY
def test_process_loop_skips_self_update_and_preserves_run_exit(tmp_path: pathlib.Path, run_exit: int) -> None:
    result, calls = _run_launcher(
        tmp_path,
        native_uv=True,
        path_uv=True,
        self_update_exit=9,
        run_exit=run_exit,
        process_loop=True,
    )

    assert result.returncode == run_exit
    assert calls == [_PROXY_COMMAND]
    assert result.stderr.splitlines() == [
        "更新本体の起動: uvキャッシュの整理中は待つ場合があります。Ctrl+Cで中断できます。",
        "uv run stderr",
    ]
    assert (tmp_path / "post-apply-calls").exists() is (run_exit == 0)


@pytest.mark.parametrize("arguments", [["logs"], ["--help"], ["-h", "--prune"]])
@pytest.mark.parametrize("run_exit", [0, 23])
@_LINUX_ONLY
def test_logs_launcher_skips_self_update(tmp_path: pathlib.Path, run_exit: int, arguments: list[str]) -> None:
    result, calls = _run_launcher(
        tmp_path, native_uv=True, path_uv=True, arguments=arguments, self_update_exit=9, run_exit=run_exit
    )

    assert result.returncode == run_exit
    assert calls == [["native", "run", "--no-project", "--script", str(_ROOT / "libexec" / "update_dotfiles.py"), *arguments]]
    assert result.stderr == "uv run stderr\n"
    assert not (tmp_path / "post-apply-calls").exists()


@pytest.mark.usefixtures("share_package_caches")
def test_logs_public_launcher_reads_saved_log_without_writing_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, real_uv: str
) -> None:
    home = tmp_path / "home"
    native_uv = home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    native_uv.parent.mkdir(parents=True)
    shutil.copy2(real_uv, native_uv)
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    for variable in (
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
    ):
        monkeypatch.setenv(variable, str(tmp_path / variable))
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", os.environ["LOCALAPPDATA"])
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    state_dir = pathlib.Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False))
    assert state_dir.is_relative_to(tmp_path)
    state_dir.mkdir(parents=True)
    expected = "2026-10-01 12:00:00,000 run=100-2 INFO 保存済みの更新\n"
    (state_dir / "update-dotfiles.log").write_text(expected, encoding="utf-8")
    (state_dir / "sync-report.json").write_text('{"status": "failed"}', encoding="utf-8")
    before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in state_dir.iterdir()}
    command = ["cmd.exe", "/d", "/c", str(_WINDOWS_LAUNCHER), "logs"] if os.name == "nt" else [str(_LAUNCHER), "logs"]

    result = subprocess.run(command, check=False, capture_output=True, encoding="utf-8", timeout=90)

    assert result.returncode == 0, result.stderr
    assert result.stdout == expected
    assert {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in state_dir.iterdir()} == before


@pytest.mark.parametrize("run_exit", [0, 23])
@pytest.mark.parametrize(
    "version",
    [
        "current",
        pytest.param("legacy", marks=pytest.mark.skipif(os.name != "nt", reason="旧バッチの読取位置はcmd.exeで検証する")),
        pytest.param("logs", marks=pytest.mark.skipif(os.name != "nt", reason="旧バッチの読取位置はcmd.exeで検証する")),
    ],
)
def test_launcher_replacement_preserves_update_exit(tmp_path: pathlib.Path, version: str, run_exit: int, real_uv: str) -> None:
    environment = dict(os.environ)
    environment.pop("CODEX_THREAD_ID", None)
    if version != "current":
        environment.pop("UV_FROZEN", None)
        environment.pop("UV_LOCKED", None)
    home = tmp_path / "home"
    native_uv = home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    native_uv.parent.mkdir(parents=True)
    shutil.copy2(real_uv, native_uv)
    launcher = tmp_path / "bin" / ("update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles")
    launcher.parent.mkdir()
    current = (_WINDOWS_LAUNCHER if os.name == "nt" else _LAUNCHER).read_bytes()
    if os.name == "nt":
        endpoint = b'"!USERPROFILE!\\.local\\bin\\dotfiles-post-apply.exe"'
        assert current.count(endpoint) == 1
        current = current.replace(endpoint, b'"!PRUNE_PROBE_PYTHON!" "!PRUNE_PROBE_SCRIPT!"')
    legacy = (_LEGACY_WINDOWS_PREFIX + "exit /b %ERRORLEVEL%\n").replace("\n", "\r\n").encode("cp932")
    logs = (_LOGS_WINDOWS_PREFIX + "exit /b %ERRORLEVEL%\n").replace("\n", "\r\n").encode("cp932")
    launcher.write_bytes({"current": current, "legacy": legacy, "logs": logs}[version])
    launcher.chmod(0o755)
    replacement = current if version != "current" else b"@echo off\r\nexit /b 99\r\n"
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    shutil.copy2(_ROOT / "libexec/update_script_run.py", libexec)
    prune_probe = libexec / "prune.py"
    prune_probe.write_text("raise SystemExit(0)\n", encoding="utf-8")
    if os.name != "nt":
        endpoint = home / ".local/bin/dotfiles-post-apply"
        endpoint.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        endpoint.chmod(0o755)
    calls = tmp_path / "update-calls"
    (libexec / "update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import pathlib\n"
        f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('update\\n')\n"
        f"pathlib.Path({str(launcher)!r}).write_bytes({replacement!r})\nraise SystemExit({run_exit})\n",
        encoding="utf-8",
    )
    environment.update(
        {"HOME": str(home), "USERPROFILE": str(home), "UV_PYTHON": sys.executable, "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1"}
    )
    environment.update(PRUNE_PROBE_PYTHON=sys.executable, PRUNE_PROBE_SCRIPT=str(prune_probe))
    command = ["cmd.exe", "/d", "/c", str(launcher)] if os.name == "nt" else [str(launcher)]

    result = subprocess.run(command, env=environment, capture_output=True, encoding="utf-8", timeout=45, check=False)

    assert launcher.read_bytes() == replacement
    assert result.returncode == run_exit, result.stdout + result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["update"]


def test_launcher_runs_cleanup_after_continued_failures_only(tmp_path: pathlib.Path, real_uv: str) -> None:
    environment = dict(os.environ)
    environment.pop("CODEX_THREAD_ID", None)
    home = tmp_path / "home"
    native_uv = home / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    native_uv.parent.mkdir(parents=True)
    shutil.copy2(real_uv, native_uv)
    (home / "state/agent-toolkit").mkdir(parents=True)
    launcher = tmp_path / "bin" / ("update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles")
    launcher.parent.mkdir()
    current = (_WINDOWS_LAUNCHER if os.name == "nt" else _LAUNCHER).read_bytes()
    calls = tmp_path / "update-calls"
    probe = (
        "import os, pathlib\n"
        f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('prune\\n')\n"
        "pathlib.Path(os.environ['DOTFILES_PRUNE_READY_FILE']).unlink(missing_ok=True)\n"
    )
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    shutil.copy2(_ROOT / "libexec/update_script_run.py", libexec)
    (libexec / "prune.py").write_text(probe, encoding="utf-8")
    if os.name == "nt":
        endpoint = b'"!USERPROFILE!\\.local\\bin\\dotfiles-post-apply.exe"'
        assert current.count(endpoint) == 1
        current = current.replace(endpoint, b'"!PRUNE_PROBE_PYTHON!" "!PRUNE_PROBE_SCRIPT!"')
    else:
        endpoint_path = home / ".local/bin/dotfiles-post-apply"
        endpoint_path.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{libexec / "prune.py"}"\n', encoding="utf-8")
        endpoint_path.chmod(0o755)
    launcher.write_bytes(current)
    launcher.chmod(0o755)
    (libexec / "update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import os, pathlib\n"
        f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('update\\n')\n"
        "pathlib.Path(os.environ['DOTFILES_PRUNE_READY_FILE']).touch()\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "LOCALAPPDATA": str(home / "state"),
            "XDG_STATE_HOME": str(home / "state"),
            "UV_PYTHON": sys.executable,
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
            "PRUNE_PROBE_PYTHON": sys.executable,
            "PRUNE_PROBE_SCRIPT": str(libexec / "prune.py"),
        }
    )
    command = ["cmd.exe", "/d", "/c", str(launcher)] if os.name == "nt" else [str(launcher)]

    result = subprocess.run(command, env=environment, capture_output=True, encoding="utf-8", timeout=45, check=False)

    assert result.returncode == 1, result.stdout + result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["update", "prune"]
    assert not list((home / "state/agent-toolkit").glob("update-prune-ready-*"))


@_LINUX_ONLY
@pytest.mark.parametrize(
    ("body_end", "cleanup", "expected"),
    [("exit 0", "exit 7", 7), ("exit 1", None, 1), ("kill -INT $PPID; exit 1", None, 130)],
    ids=["cleanup-fails", "cleanup-missing", "interrupted"],
)
def test_launcher_leaves_no_ready_mark_when_cleanup_does_not_remove_it(
    tmp_path: pathlib.Path, body_end: str, cleanup: str | None, expected: int
) -> None:
    home = tmp_path / "home"
    created = tmp_path / "created"
    commands = {"uv": f'mkdir -p "$XDG_STATE_HOME/agent-toolkit"\ntouch "$DOTFILES_PRUNE_READY_FILE" "{created}"\n{body_end}'}
    if cleanup is not None:
        commands["dotfiles-post-apply"] = cleanup
    for name, body in commands.items():
        path = home / ".local/bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    environment = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
    }
    result = subprocess.run([_LAUNCHER], env=environment, capture_output=True, encoding="utf-8", timeout=30, check=False)
    assert result.returncode == expected, result.stdout + result.stderr
    assert created.exists()
    assert not list((tmp_path / "state/agent-toolkit").iterdir())


@_LINUX_ONLY
@pytest.mark.skipif(os.name == "nt", reason="Bashランチャーの異常終了と診断受渡しを検査する")
@pytest.mark.parametrize("acknowledged", [False, True])
@pytest.mark.parametrize("job", [False, True])
def test_launcher_bootstrap_diagnostic_survives_runtime_launch_failure(
    tmp_path: pathlib.Path, acknowledged: bool, job: bool
) -> None:
    home = tmp_path / "home"
    uv = home / ".local/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.write_text("#!/bin/bash\nexit 19\n", encoding="utf-8")
    uv.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "update-dotfiles"
    shutil.copy2(_LAUNCHER, launcher)
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    (libexec / "update_bootstrap.sh").write_text(
        "export UPDATE_DOTFILES_BOOTSTRAP_FAILURES=$'管理Pythonの更新: exit=17\\tsaved\\n'\n"
        "if [[ -n ${CODEX_THREAD_ID:-} ]]; then python_path=$1; fi\n"
        "report_deferred_bootstrap() { echo '詳細: fixture.log' >&2; }\n",
        encoding="utf-8",
    )
    if acknowledged:
        uv.write_text(
            '#!/bin/bash\nmkdir -p "${UPDATE_DOTFILES_BOOTSTRAP_ACK%/*}"\n'
            'touch "$UPDATE_DOTFILES_BOOTSTRAP_ACK"\nprintf "%s\\n" "詳細: fixture.log" >&2\nexit 19\n',
            encoding="utf-8",
        )
    result = subprocess.run(
        [launcher],
        env={"HOME": str(home), "PATH": os.environ["PATH"], **({"CODEX_THREAD_ID": "fixture"} if job else {})},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    assert result.returncode == 19
    assert result.stderr.count("詳細: fixture.log") == 1
    assert not list(home.rglob("*.bootstrap"))


@_LINUX_ONLY
def test_path_uv_is_not_used_when_native_uv_is_absent(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=False, path_uv=True)

    assert result.returncode == 127
    assert not calls
    assert "https://docs.astral.sh/uv/getting-started/installation/" in result.stderr
    assert "update-dotfilesを再実行してください" in result.stderr


@_LINUX_ONLY
def test_missing_uv_returns_127(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=False, path_uv=False)

    assert result.returncode == 127
    assert not calls
    assert "https://docs.astral.sh/uv/getting-started/installation/" in result.stderr
    assert "update-dotfilesを再実行してください" in result.stderr


def _windows_warning_script(content: str) -> str:
    (warning_line,) = [
        line
        for line in content.splitlines()
        if line.startswith('if "%UV_SELF_UPDATE_FAILED%"=="1" powershell.exe ') and '-Command "' in line
    ]
    script = warning_line.split('-Command "', maxsplit=1)[1]
    assert script.endswith('"')
    return script.removesuffix('"')


# test-copy-contract: Windowsの配布形式と旧バッチが再開する終了処理の構造を検査する。
def test_windows_launcher_preserves_encoding_and_uv_contract() -> None:
    raw = _WINDOWS_LAUNCHER.read_bytes()
    assert b"\n" not in raw.replace(b"\r\n", b"")
    content = raw.decode("cp932")
    assert 'set "UV=%USERPROFILE%\\.local\\bin\\uv.exe"' in content
    assert "update_bootstrap.ps1" in content
    assert "python install --upgrade" not in content
    assert 'call set "UPDATE_DOTFILES_EXIT=%%ERRORLEVEL%%"' in content
    assert "exit /b !UPDATE_DOTFILES_EXIT!" in content
    assert "[Console]::IsErrorRedirected" in _windows_warning_script(content)


@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="Windows PowerShellが必要")
def test_windows_warning_redirects_as_utf8_without_bom() -> None:
    content = _WINDOWS_LAUNCHER.read_bytes().decode("cp932")
    script = _windows_warning_script(content)
    environment = os.environ.copy()
    environment["UV_SELF_UPDATE_WARNING"] = _UPDATE_WARNING

    result = subprocess.run(  # noqa: S603
        ["powershell.exe", "-NoLogo", "-NoProfile", "-Command", script],
        env=environment,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert not result.stdout
    assert result.stderr == f"{_UPDATE_WARNING}\r\n".encode()


@pytest.mark.parametrize("run_exit,prune_exit", [(0, 0), (23, 0), (0, 9)])
@_LINUX_ONLY
def test_prune_invokes_post_apply_after_successful_update(tmp_path: pathlib.Path, run_exit: int, prune_exit: int) -> None:
    home = tmp_path / "home"
    _write_fake_uv(home / ".local" / "bin" / "uv", "native")
    post_apply = home / ".local" / "bin" / "dotfiles-post-apply"
    post_apply.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$PRUNE_CALL_LOG"\n' + f"exit {prune_exit}\n", encoding="utf-8"
    )
    post_apply.chmod(0o755)
    path_dir = _make_path(tmp_path, with_uv=False)
    environment = {
        **os.environ,
        "HOME": str(home),
        "PATH": str(path_dir),
        "UV_CALL_LOG": str(tmp_path / "uv-calls"),
        "PRUNE_CALL_LOG": str(tmp_path / "prune-calls"),
        "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
        "UV_RUN_EXIT": str(run_exit),
    }
    environment.pop("CODEX_THREAD_ID", None)
    bash = shutil.which("bash")
    assert bash is not None

    result = subprocess.run(
        [bash, str(_LAUNCHER), "--prune", "--prune"], env=environment, capture_output=True, text=True, check=False
    )

    assert result.returncode == (run_exit or prune_exit), result.stderr
    if run_exit:
        assert not (tmp_path / "prune-calls").exists()
    else:
        assert (tmp_path / "prune-calls").read_text(encoding="utf-8") == "--prune-only-if-minimal --prune --prune\n"


_PUBLISHED_ARGS = ["--published-head", "a" * 40]


def _published_post_apply_probe(lock: pathlib.Path, marker: pathlib.Path) -> str:
    return (
        "import contextlib, pathlib, sys, types\n"
        f"sys.path[:0] = {[str(_ROOT), str(_ROOT / 'agent-toolkit')]!r}\n"
        "from pytools import post_apply\n"
        "post_apply.dotfiles_mode.select = lambda value: None\n"
        "post_apply._configure_logging = contextlib.nullcontext\n"
        f"post_apply.prune_installation.update_lock_path = lambda: pathlib.Path({str(lock)!r})\n"
        "def prune(**kwargs):\n"
        f"    with pathlib.Path({str(marker)!r}).open('a', encoding='utf-8') as output:\n"
        "        output.write('post-apply\\n')\n"
        "    return types.SimpleNamespace(notices=(), failure=None)\n"
        "post_apply.prune_installation.run = prune\n"
        "post_apply.main(sys.argv[1:], runner=lambda: ([], []))\n"
    )


@pytest.mark.parametrize(
    "run_exit,prune_exit,arguments",
    [
        (0, 0, ["--prune", "--prune"]),
        (0, 0, ["--prune", *_PUBLISHED_ARGS]),
        (23, 0, ["--prune"]),
        (0, 9, ["--prune"]),
        (0, 0, []),
        (0, 0, ["--mode", "full"]),
        (0, 0, ["--mode", "minimal"]),
        (0, 0, ["--help", "--prune"]),
        (0, 0, ["--prune", "-h"]),
        (0, 0, ["logs", "--prune"]),
    ],
)
def test_public_launcher_prune_boundary_with_real_uv(
    tmp_path: pathlib.Path,
    real_uv: str,
    run_exit: int,
    prune_exit: int,
    arguments: list[str],
) -> None:
    home = tmp_path / "home with spaces !literal!"
    native_uv = home / ".local/bin" / ("uv.exe" if os.name == "nt" else "uv")
    native_uv.parent.mkdir(parents=True)
    shutil.copy2(real_uv, native_uv)
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    shutil.copy2(_ROOT / "libexec/update_script_run.py", libexec)
    calls = tmp_path / "calls"
    (libexec / "update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import argparse, os, pathlib, subprocess, sys\n"
        "assert os.environ.get('DOTFILES_PRUNE_OUTSIDE_UV') == '1'\n"
        f"{_LOCK_WAIT_ASSERTION}\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('action', nargs='?')\n"
        "parser.add_argument('--prune', action='store_true')\n"
        "parser.add_argument('--mode', choices=['minimal', 'full'])\n"
        "parser.add_argument('--published-head')\n"
        "parser.parse_args()\n"
        "subprocess.run([sys.executable, '-c', "
        "\"import sys; print('Installed 29 packages in 123ms',file=sys.stderr)\"], check=True)\n"
        f"pathlib.Path({str(calls)!r}).write_text('update\\n', encoding='utf-8')\n"
        f"raise SystemExit({run_exit})\n",
        encoding="utf-8",
    )
    probe = tmp_path / "prune.py"
    probe.write_text(
        "import os, pathlib, sys\n"
        "assert 'PYTHONPATH' not in os.environ\n"
        f"assert sys.argv[1:] == {['--prune-only-if-minimal', *arguments]!r}\n"
        f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('post-apply\\n')\n"
        "if '--prune' not in sys.argv and 'minimal' not in sys.argv:\n"
        "    raise SystemExit(0)\n"
        "if os.name != 'nt':\n"
        "    import fcntl\n"
        "    with (pathlib.Path(os.environ['UV_CACHE_DIR']) / '.lock').open('a+b') as lock:\n"
        "        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('prune\\n')\n"
        f"raise SystemExit({prune_exit})\n",
        encoding="utf-8",
    )
    if "--published-head" in arguments:
        probe.write_text(
            _published_post_apply_probe(tmp_path / "prune.lock", calls)
            + f"with pathlib.Path({str(calls)!r}).open('a', encoding='utf-8') as output:\n"
            + "    output.write('prune\\n')\n",
            encoding="utf-8",
        )
    launcher = tmp_path / "bin" / ("update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles")
    launcher.parent.mkdir()
    if os.name == "nt":
        source = _WINDOWS_LAUNCHER.read_bytes().decode("cp932")
        endpoint = '"!USERPROFILE!\\.local\\bin\\dotfiles-post-apply.exe"'
        assert source.count(endpoint) == 1
        source = source.replace(endpoint, '"!PRUNE_PROBE_PYTHON!" "!PRUNE_PROBE_SCRIPT!"')
        launcher.write_bytes(source.encode("cp932"))
        command = ["cmd.exe", "/d", "/c", str(launcher)]
    else:
        shutil.copy2(_LAUNCHER, launcher)
        endpoint_script = home / ".local/bin/dotfiles-post-apply"
        endpoint_script.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "{probe}" "$@"\n', encoding="utf-8")
        endpoint_script.chmod(0o755)
        command = [str(launcher)]
    environment = dict(os.environ)
    environment.pop("CODEX_THREAD_ID", None)
    environment.pop("UV_LOCK_TIMEOUT", None)
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "UV_PYTHON": sys.executable,
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
            "PRUNE_PROBE_PYTHON": sys.executable,
            "PRUNE_PROBE_SCRIPT": str(probe),
            "PYTHONPATH": str(tmp_path / "distribution"),
        }
    )
    command.extend(arguments)

    result = subprocess.run(command, env=environment, capture_output=True, timeout=45, check=False)

    help_requested = "--help" in arguments or "-h" in arguments
    update_only = help_requested or arguments[0:1] == ["logs"]
    prune = ("--prune" in arguments or "minimal" in arguments) and not update_only
    assert result.returncode == (run_exit or (prune_exit if prune else 0)), result.stdout + result.stderr
    observed = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    expected = [] if help_requested else ["update"]
    if not update_only and not run_exit:
        expected.append("post-apply")
        if prune:
            expected.append("prune")
    assert observed == expected
    assert (b"Installed 29 packages in 123ms" in result.stderr) is not help_requested
    notice = "更新本体の起動: uvキャッシュの整理中は待つ場合があります。Ctrl+Cで中断できます。"
    assert (notice.encode() in result.stderr) is not update_only


@pytest.mark.parametrize("run_exit", [0, 23])
def test_public_codex_launcher_uses_native_worker_and_saved_job(
    tmp_path: pathlib.Path,
    real_uv: str,
    run_exit: int,
) -> None:
    environment = dict(os.environ)
    environment.pop("UV_LOCK_TIMEOUT", None)
    home = tmp_path / "home with spaces"
    native = home / ".local/bin" / ("uv.exe" if os.name == "nt" else "uv")
    native.parent.mkdir(parents=True)
    shutil.copy2(real_uv, native)
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    shutil.copy2(_ROOT / "libexec/update_script_run.py", libexec)
    job_source = (_ROOT / "libexec/update_dotfiles_job.py").read_text(encoding="utf-8")
    endpoint = 'str(home_bin / ("dotfiles-post-apply.exe" if sys.platform == "win32" else "dotfiles-post-apply"))'
    assert job_source.count(endpoint) == 1
    job_source = job_source.replace(endpoint, 'sys.executable, str(_ROOT / "libexec/prune.py")')
    (libexec / "update_dotfiles_job.py").write_text(job_source, encoding="utf-8")
    for name in (
        "update_bootstrap.ps1",
        "update_stage.ps1",
        "update_stage_job.ps1",
        "atk_serve_service.ps1",
        "locking_process.ps1",
        "desktop_commander_mcp.ps1",
        "update_stopped.ps1",
        "update_resume_stopped.ps1",
        "update_stopped_services.py",
        "update_bootstrap.sh",
        "update_stage.sh",
        "uv_output.sh",
        "uv_output.ps1",
        "uv_output_patterns.txt",
    ):
        shutil.copy2(_ROOT / "libexec" / name, libexec / name)
    prune_calls = tmp_path / "prune-calls"
    (libexec / "prune.py").write_text(_published_post_apply_probe(tmp_path / "prune.lock", prune_calls), encoding="utf-8")
    counter = tmp_path / "updates"
    (libexec / "update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import os, pathlib, sys\n"
        f"assert sys.argv[1:] == {_PUBLISHED_ARGS!r}\n"
        f"{_LOCK_WAIT_ASSERTION}\n"
        f"with pathlib.Path({str(counter)!r}).open('a', encoding='utf-8') as output:\n"
        "    output.write('update\\n')\n"
        "print('worker update', flush=True)\n"
        f"raise SystemExit({run_exit})\n",
        encoding="utf-8",
    )
    launcher = tmp_path / "bin" / ("update-dotfiles.cmd" if os.name == "nt" else "update-dotfiles")
    launcher.parent.mkdir()
    shutil.copy2(_WINDOWS_LAUNCHER if os.name == "nt" else _LAUNCHER, launcher)
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CODEX_THREAD_ID": "public-job-thread",
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
            "UV_PYTHON": sys.executable,
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        }
    )
    for name in (
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
    ):
        environment[name] = str(tmp_path / name)
    environment["WIN_PD_OVERRIDE_LOCAL_APPDATA"] = environment["LOCALAPPDATA"]
    command = ["cmd.exe", "/d", "/c", str(launcher)] if os.name == "nt" else [str(launcher)]
    result = subprocess.run(
        [*command, *_PUBLISHED_ARGS], env=environment, capture_output=True, encoding="utf-8", check=False, timeout=90
    )
    assert result.returncode == run_exit, result.stdout + result.stderr
    assert "worker update" in result.stdout
    job_id = next(line.partition(": ")[2] for line in result.stdout.splitlines() if line.startswith("更新ジョブ: "))
    for arguments in (["job", job_id], ["job"]):
        retrieved = subprocess.run(
            [*command, *arguments], env=environment, capture_output=True, encoding="utf-8", check=False, timeout=45
        )
        assert retrieved.returncode == run_exit, retrieved.stdout + retrieved.stderr
        assert f"job {job_id}: 終了 exit={run_exit}" in retrieved.stdout
    assert counter.read_text(encoding="utf-8").splitlines() == ["update"]
    assert (prune_calls.read_text(encoding="utf-8").splitlines() if prune_calls.exists() else []) == (
        [] if run_exit else ["post-apply"]
    )


@_LINUX_ONLY
def test_missing_python_aborts_after_install_recovery(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=True, path_uv=False, python_upgrade_exit=17, python_find_exit=2)
    assert result.returncode == 17
    assert calls.count(["native", "python", "install", "3.15"]) == 2
    assert not any(row[1] == "run" for row in calls)


@_LINUX_ONLY
def test_missing_timeout_never_starts_unbounded_update(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=True, path_uv=False, timeout_available=False)
    assert result.returncode == 127
    assert not calls
    assert "coreutils" in result.stderr


@_LINUX_ONLY
def test_bootstrap_timeout_continues_with_existing_python(tmp_path: pathlib.Path) -> None:
    result, calls = _run_launcher(tmp_path, native_uv=True, path_uv=False, stall_upgrade=True)
    assert result.returncode == 0, result.stderr
    assert "exit=124" in result.stderr
    assert any(row[1] == "run" for row in calls)


@pytest.mark.parametrize("stage", ["uvの導入", "uvの自己更新", "管理Pythonの更新", "管理Pythonの導入"])
@pytest.mark.parametrize("failure_code", [17, 124])
@_LINUX_ONLY
def test_bootstrap_native_failures_from_public_launcher(tmp_path: pathlib.Path, stage: str, failure_code: int) -> None:
    result, calls = _run_launcher(
        tmp_path,
        native_uv=stage != "uvの導入",
        path_uv=False,
        run_exit=1,
        self_update_exit=failure_code if stage == "uvの自己更新" else 0,
        python_upgrade_exit=failure_code if stage in {"管理Pythonの更新", "管理Pythonの導入"} else 0,
        python_find_exit=2 if stage == "管理Pythonの導入" else 0,
        installer_exit=failure_code if stage == "uvの導入" else None,
        stall_stage=stage if failure_code == 124 else "",
    )
    assert stage in result.stderr
    if stage in {"uvの自己更新", "管理Pythonの更新"}:
        assert any(call[1:2] == ["run"] for call in calls)
        assert result.returncode == 1
    else:
        assert not any(call[1:2] == ["run"] for call in calls)
        if stage == "管理Pythonの導入":
            assert sum(call[1:] == ["python", "install", "3.15"] for call in calls) == 2
        assert result.returncode != 0

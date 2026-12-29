import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _test_helpers import POSIX_UPDATE_STAGE_JOB

_ROOT = Path(__file__).resolve().parent
_ROUTINE = "Resolved 128 packages in 826ms"
_EXECUTABLES = "Installed 35 executables: test-example, token-inspect"
_CHANGE = " ~ pytools==0.1.0"
_WARNING = "warning: add the tool directory to PATH"
_ACTION = "Run uv tool update-shell to update PATH"
_COLOR_WARNING = "\x1b[1m\x1b[33mwarning\x1b[39m\x1b[0m\x1b[1m:\x1b[0m tool directory is not on PATH"
_COLOR_ACTION = "\x1b[1mRun\x1b[0m uv tool update-shell"
_CONTINUATION = "\x1b[2m  then restart the shell\x1b[0m"
_LAST_WARNING = "\x1b[33mwarning\x1b[0m: last diagnostic before interrupt"
_ERROR = "error: cannot install the tool"


@pytest.mark.linux_vm
@pytest.mark.windows
@pytest.mark.parametrize("shell", ["bash", "powershell"])
@pytest.mark.parametrize(
    ("code", "save", "missing"),
    [(code, save, False) for code in (0, 19, 130) for save in (True, False)] + [(19, True, True)],
)
def test_uv_reinstall_output(tmp_path: Path, shell: str, code: int, save: bool, missing: bool) -> None:
    if code == 130 and os.name == "nt":
        pytest.skip("隔離したPOSIX前景プロセス群へのSIGINTを使う")
    powershell = shell == "powershell"
    program = (shutil.which("powershell.exe") or shutil.which("pwsh")) if powershell else shutil.which("bash")
    chezmoi = shutil.which("chezmoi")
    if not program or not chezmoi or (not powershell and sys.platform == "win32"):
        pytest.skip("対象シェルとchezmoiが必要")
    home = tmp_path / "home"
    binary = home / ".local/bin"
    binary.mkdir(parents=True)
    root = tmp_path / "project"
    helpers = root / "libexec"
    helpers.mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project.scripts]\nexample = "example:main"\n', encoding="utf-8")
    for name in (
        "update_stage.sh",
        "uv_output.sh",
        "uv_output.ps1",
        "uv_output_patterns.txt",
        "atk_serve_service.ps1",
        "update_stopped.ps1",
        "update_stage.ps1",
        "update_stage_job.ps1",
    ):
        shutil.copy2(_ROOT / "libexec" / name, helpers / name)
    with (helpers / "update_stopped.ps1").open("a", encoding="utf-8") as stream:
        stream.write("\nfunction Test-DesktopCommanderMcpRole { $true }\n")
    (helpers / "desktop_commander_mcp.ps1").write_text(
        """
function Invoke-DesktopCommanderMcpStop {
    Set-UpdateStoppedMarker 'DesktopCommanderBridge'
    Add-Content $env:CALLS 'stop'
    'DesktopCommanderBridge'
}
function Invoke-DesktopCommanderMcpStart {
    Add-Content $env:CALLS 'resume'
    Remove-Item (Join-Path (Get-UpdateStoppedDirectory) 'DesktopCommanderBridge')
    'DesktopCommanderBridge'
}
""",
        encoding="utf-8-sig",
    )
    (helpers / "locking_process.ps1").write_text(
        "function Get-PytoolsEnvLockingProcess {}\nfunction Invoke-PytoolsMediaRemoteStop { param($Processes) }\n",
        encoding="utf-8-sig",
    )
    (binary / ("example.exe" if powershell else "example")).touch(mode=0o755)
    lines = [_ROUTINE, _EXECUTABLES, "Checking the package cache", _CHANGE, _WARNING, _ACTION]
    lines += [_COLOR_WARNING, _COLOR_ACTION, _CONTINUATION]
    if code:
        lines += ["diagnostic token=fixture-value", _ERROR, "hint: retry the installation"]
    interrupt = tmp_path / "interrupt.py"
    if code == 130:
        interrupt.write_text(
            "import os, pathlib, signal, time\n"
            "screen = pathlib.Path(os.environ['SCREEN'])\n"
            "signal.alarm(600)\n"
            f"while {_WARNING.encode()!r} not in screen.read_bytes():\n"
            "    time.sleep(0.01)\n"
            f"os.write(2, {_LAST_WARNING.encode()!r} + b'\\n')\n"
            "os.killpg(os.getsid(0), signal.SIGINT)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
    if os.name == "nt":
        (binary / "uv.cmd").write_text(
            '@echo off\nif "%2"=="dir" (echo %USERPROFILE%& exit /b 0)\n'
            + "".join(f"echo {line} 1>&2\n" for line in lines)
            + f"exit /b {code}\n",
            encoding="ascii",
        )
    else:
        uv = binary / "uv"
        uv.write_text(
            '#!/bin/sh\nif [ "$2" = dir ]; then echo "$HOME"; exit 0; fi\n'
            + "".join(f"echo '{line}' >&2\n" for line in lines)
            + (f"exec {shlex.quote(sys.executable)} {shlex.quote(str(interrupt))}\n" if code == 130 else f"exit {code}\n"),
            encoding="ascii",
        )
        uv.chmod(0o755)
    suffix = "-windows.ps1" if powershell else ".sh"
    template = _ROOT / f".chezmoi-source/run_after_post-apply{suffix}.tmpl"
    rendered = subprocess.check_output(
        [
            chezmoi,
            "--source",
            str(_ROOT / ".chezmoi-source"),
            "--working-tree",
            str(root),
            "execute-template",
            "--file",
            str(template),
        ],
        encoding="utf-8",
    )
    if powershell:
        installer = helpers / "install_mouse_prompt.ps1"
        if sys.platform == "linux":
            (home / ".config").mkdir(exist_ok=True)
            (home / ".config/user-dirs.dirs").write_text('XDG_DOCUMENTS_DIR="$HOME/redirected"\n', encoding="utf-8")
            shutil.copy2(_ROOT / "libexec" / installer.name, installer)
        else:
            installer.write_text("param([string]$Documents)\n", encoding="utf-8-sig")
        if os.name != "nt":
            rendered = POSIX_UPDATE_STAGE_JOB + rendered.removeprefix("\ufeff")
        if not missing:
            rendered = rendered.replace(".local\\bin\\dotfiles-post-apply.exe", ".local\\bin\\consumer.ps1")
            (binary / "consumer.ps1").write_text("if ($env:DOTFILES_PYTOOLS_INSTALL_STATE -eq 'failed') { exit 23 }; exit 0\n")
    elif not missing:
        consumer = binary / "dotfiles-post-apply"
        consumer.write_text('#!/bin/sh\n[ "$DOTFILES_PYTOOLS_INSTALL_STATE" != failed ] || exit 23\n')
        consumer.chmod(0o755)
    script = tmp_path / ("apply.ps1" if powershell else "apply.sh")
    script.write_text(rendered.removeprefix("\ufeff"), encoding="utf-8-sig" if powershell else "utf-8")
    state = tmp_path / "state"
    if powershell and missing:
        marker = state / "dotfiles/update-stopped/DesktopCommanderBridge"
        marker.parent.mkdir(parents=True)
        marker.touch()
    log = state / "agent-toolkit" / ("uv-pytools-failed.log" if code else "uv-pytools.log")
    if not save:
        log.mkdir(parents=True)
        if not powershell:
            remove = binary / "rm"
            remove.write_text("#!/bin/sh\nexit 1\n")
            remove.chmod(0o755)
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "LOCALAPPDATA": str(state),
        "XDG_STATE_HOME": str(state),
        "XDG_CACHE_HOME": str(state),
        "SCREEN": str(tmp_path / "stderr"),
        "CALLS": str(tmp_path / "calls"),
        "UPDATE_DOTFILES_RESUMES_SERVICES": "" if save else "1",
        "PATH": str(binary) + os.pathsep + os.environ["PATH"],
    }
    command = [program, *(["-NoProfile", "-File"] if powershell else []), str(script)]
    with (tmp_path / "stderr").open("wb") as errors:
        result = subprocess.run(
            command,
            env=env,
            stdout=subprocess.PIPE,
            stderr=errors,
            encoding="utf-8",
            check=False,
            start_new_session=code == 130,
        )
    stderr = (tmp_path / "stderr").read_text(encoding="utf-8")
    screen = result.stdout + stderr
    assert "Set-StrictMode:" not in screen
    if missing:
        assert result.returncode == 1, screen
        assert "dotfiles-post-apply" in stderr and "uv tool install" in stderr and "update-dotfiles" in stderr
    elif code == 130:
        assert result.returncode == 130, screen
        assert stderr.count(_LAST_WARNING) == 1
        lines.append(_LAST_WARNING)
    else:
        assert result.returncode == (23 if code else 0), screen
    assert (state / "dotfiles/pytools.hash").exists() is (not code)
    if powershell:
        calls = tmp_path / "calls"
        if missing:
            assert calls.read_text(encoding="utf-8").splitlines() == ["resume"]
        else:
            assert not calls.exists()
        assert not (state / "dotfiles/update-stopped/DesktopCommanderBridge").exists()
    if powershell and sys.platform == "linux":
        for edition in ("WindowsPowerShell", "PowerShell"):
            profile = home / "redirected" / edition / "Microsoft.PowerShell_profile.ps1"
            assert "mouse_prompt.ps1" in profile.read_text(encoding="utf-8")
    if save:
        detail = log.read_text(encoding="utf-8")
        assert all(line in detail for line in lines if "token=" not in line)
        assert "fixture-value" not in detail
        assert _ROUTINE not in screen and _EXECUTABLES not in screen and "Checking the package cache" not in screen
        assert all(line in screen for line in (_CHANGE, _WARNING, _ACTION, _COLOR_WARNING, _COLOR_ACTION, _CONTINUATION))
        if code:
            assert _ERROR in screen and str(log) in screen
            assert "hint: retry the installation" in screen
    else:
        assert "保存できません" in stderr and str(log) in stderr
        assert all(line in stderr for line in lines)


@pytest.mark.linux_vm
@pytest.mark.windows
@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_missing_rules_show_every_line_and_keep_the_previous_log(tmp_path: Path, shell: str) -> None:
    powershell = shell == "powershell"
    program = (shutil.which("powershell.exe") or shutil.which("pwsh")) if powershell else shutil.which("bash")
    if not program or (not powershell and sys.platform == "win32"):
        pytest.skip("対象シェルが必要")
    helper = tmp_path / ("uv_output.ps1" if powershell else "uv_output.sh")
    shutil.copy2(_ROOT / "libexec" / helper.name, helper)
    log = tmp_path / "state/agent-toolkit/uv-pytools-failed.log"
    log.parent.mkdir(parents=True)
    log.write_text("previous", encoding="utf-8")
    script = tmp_path / ("run.ps1" if powershell else "run.sh")
    if powershell:
        script.write_text(
            f". '{helper}'\n$record = New-UvOutput\n$record.WriteLine('{_ROUTINE}')\n$record.WriteLine('{_ERROR}')\n"
            "Complete-UvOutput pytools $record 19\nexit $(if ($record.SavedLog) { 1 } else { 19 })\n",
            encoding="utf-8-sig",
        )
    else:
        script.write_text(
            f". '{helper}'\nfail() {{ printf '%s\\n' '{_ROUTINE}' '{_ERROR}'; return 19; }}\n"
            "with_uv_output pytools capture_uv_command fail\n",
            encoding="utf-8",
        )
    result = subprocess.run(
        [program, *(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"] if powershell else []), str(script)],
        env={**os.environ, "LOCALAPPDATA": str(tmp_path / "state"), "XDG_STATE_HOME": str(tmp_path / "state")},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 19, result.stderr
    assert _ROUTINE in result.stderr and _ERROR in result.stderr
    assert "詳細:" not in result.stderr
    assert [path.name for path in log.parent.iterdir()] == [log.name]
    assert log.read_text(encoding="utf-8") == "previous"

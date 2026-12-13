"""共通の再開（`libexec/update_stopped.ps1`）と、cmd.exeの終了経路からの再開をWindowsで実行して検証する。

pyfltr: allow-comment
"""

import os
import pathlib
import shutil
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PS = shutil.which("powershell.exe")

pytestmark = pytest.mark.skipif(os.name != "nt" or _PS is None, reason="cmd.exeとWindows PowerShellの挙動はWindowsで検証する")

_DESKTOP_COMMANDER_STUB = (
    "function Invoke-DesktopCommanderMcpStart {\n"
    "    Add-Content -LiteralPath $env:CALLS -Value 'start'\n"
    "    Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'dotfiles\\update-stopped\\desktop-commander-mcp')\n"
    "    @('DesktopCommanderBridge')\n}\n"
)


def _libexec(tmp_path: pathlib.Path) -> pathlib.Path:
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    for name in ("update_stopped.ps1", "update_resume_stopped.ps1"):
        shutil.copy2(_ROOT / "libexec" / name, libexec / name)
    (libexec / "desktop_commander_mcp.ps1").write_text(_DESKTOP_COMMANDER_STUB, encoding="utf-8-sig")
    return libexec


def _environment(tmp_path: pathlib.Path, *names: str) -> dict[str, str]:
    local = tmp_path / "local"
    stopped = local / "dotfiles" / "update-stopped"
    stopped.mkdir(parents=True)
    for name in names:
        (stopped / name).touch()
    environment = dict(os.environ)
    environment.update(
        LOCALAPPDATA=str(local),
        APPDATA=str(tmp_path / "roaming"),
        USERPROFILE=str(tmp_path / "home"),
        CALLS=str(tmp_path / "calls"),
    )
    return environment


def _resume(libexec: pathlib.Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    assert _PS is not None
    return subprocess.run(
        [_PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(libexec / "update_resume_stopped.ps1")],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )


def _calls(tmp_path: pathlib.Path) -> list[str]:
    calls = tmp_path / "calls"
    return calls.read_text(encoding="utf-8-sig").splitlines() if calls.exists() else []


def test_resume_starts_stopped_and_keeps_unknown_markers(tmp_path: pathlib.Path) -> None:
    """目印のある常駐を起動して目印を消し、知らない名前の目印は新しい版の再開に任せて残す。  pyfltr: allow-comment"""
    environment = _environment(tmp_path, "desktop-commander-mcp", "future-service")
    result = _resume(_libexec(tmp_path), environment)
    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path) == ["start"]
    assert "DesktopCommanderBridgeを再開しました" in result.stderr
    stopped = tmp_path / "local" / "dotfiles" / "update-stopped"
    assert sorted(path.name for path in stopped.iterdir()) == ["future-service"]


def test_media_remote_resume_failure_keeps_marker(tmp_path: pathlib.Path) -> None:
    """pytoolsがなく起動できない回は、失敗を伝えて目印を残し、終了コードは変えない。  pyfltr: allow-comment"""
    environment = _environment(tmp_path, "media-remote")
    result = _resume(_libexec(tmp_path), environment)
    assert result.returncode == 0, result.stderr
    assert "再開できません" in result.stderr
    assert "pytoolsのPythonが見つかりません" in result.stderr
    assert (tmp_path / "local" / "dotfiles" / "update-stopped" / "media-remote").exists()


def _launcher(tmp_path: pathlib.Path, bootstrap: str) -> pathlib.Path:
    libexec = tmp_path / "libexec"
    libexec.mkdir()
    (libexec / "update_bootstrap.ps1").write_text(bootstrap, encoding="utf-8-sig")
    (libexec / "update_resume_stopped.ps1").write_text(
        "Add-Content -LiteralPath $env:CALLS -Value 'resume'\nexit 0\n", encoding="utf-8-sig"
    )
    launcher = tmp_path / "bin" / "update-dotfiles.cmd"
    launcher.parent.mkdir()
    shutil.copy2(_ROOT / "bin" / "update-dotfiles.cmd", launcher)
    return launcher


@pytest.mark.parametrize("stopped", [True, False], ids=["止めた常駐あり", "止めた常駐なし"])
@pytest.mark.parametrize("route", ["bootstrap", "body", "job-bootstrap"])
def test_launcher_resumes_on_exit_paths(tmp_path: pathlib.Path, route: str, stopped: bool) -> None:
    """bootstrapの失敗、本体を起動できない回、jobのbootstrapの失敗のどれでも、終了前に共通の再開を通る。

    pyfltr: allow-comment
    """
    bootstrap = "exit 7\n" if route == "bootstrap" else "if ($PrepareOnly) { exit 1 }\nexit 0\n"
    if route != "bootstrap":
        bootstrap = "param($UvPath, [switch]$PrepareOnly, [switch]$PrintPython, [switch]$ReportOnly)\n" + bootstrap
    launcher = _launcher(tmp_path, bootstrap)
    environment = _environment(tmp_path, *(["desktop-commander-mcp"] if stopped else []))
    environment.pop("CODEX_THREAD_ID", None)
    environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", None)
    if route == "job-bootstrap":
        environment["CODEX_THREAD_ID"] = "fixture"
    # uv.exeがないため、本体の経路では本体を起動できずに終わる。  pyfltr: allow-comment
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", str(launcher)],
        env=environment,
        capture_output=True,
        encoding="cp932",
        errors="replace",
        check=False,
        timeout=60,
    )
    expected = {"bootstrap": 7, "job-bootstrap": 1}.get(route)
    if expected is None:
        assert result.returncode != 0, result.stdout + result.stderr
    else:
        assert result.returncode == expected, result.stdout + result.stderr
    assert _calls(tmp_path) == (["resume"] if stopped else [])


def test_job_retrieval_does_not_stop_services(tmp_path: pathlib.Path) -> None:
    """jobの結果の再取得は更新しないため、bootstrapに常駐を止めさせない（止めると再開する層がない）。  pyfltr: allow-comment"""
    launcher = _launcher(
        tmp_path,
        "param($UvPath, [switch]$PrepareOnly, [switch]$PrintPython, [switch]$ReportOnly, [switch]$SkipServiceStop)\n"
        'Add-Content -LiteralPath $env:CALLS -Value "skip=$SkipServiceStop"\nexit 1\n',
    )
    environment = _environment(tmp_path)
    for name in ("CODEX_THREAD_ID", "AGENT_TOOLKIT_PROCESS_LOOP_SESSION"):
        environment.pop(name, None)
    for arguments, expected in ((["job", "00000000-0000-0000-0000-000000000000"], "skip=True"), ([], "skip=False")):
        (tmp_path / "calls").unlink(missing_ok=True)
        if not arguments:
            environment["CODEX_THREAD_ID"] = "fixture"
            environment["AGENT_TOOLKIT_PROCESS_LOOP_SESSION"] = "1"
        subprocess.run(
            ["cmd.exe", "/d", "/c", str(launcher), *arguments],
            env=environment,
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert _calls(tmp_path) == [expected]

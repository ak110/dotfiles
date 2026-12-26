import contextlib
import importlib
import json
import os
import pathlib
import shutil
import subprocess
from collections.abc import Generator, Mapping

import psutil
import pytest

from _test_helpers import POSIX_UPDATE_STAGE_JOB

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PS = shutil.which("powershell.exe") or shutil.which("pwsh")


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellが利用できない")
def test_stage_command_line_quotes_empty_quotes_and_trailing_backslash() -> None:
    assert _PS is not None
    result = subprocess.run(
        [
            _PS,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            r""". './libexec/update_stage_job.ps1'; ConvertTo-WindowsCommandLine @('', 'a"b', 'C:\space path\')""",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    assert result.stdout.strip() == r'''"" "a\"b" "C:\space path\\"'''


_NATIVE_SOURCE = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
public class Program {
    public static int Main(string[] args) {
        string stage = "";
        string self = System.Reflection.Assembly.GetExecutingAssembly().Location;
        if (args.Length > 0 && args[0] == "--middle") {
            using (Process child = Process.Start(new ProcessStartInfo(self, "--child") { UseShellExecute=false })) {
                string marker = Path.Combine(Environment.GetEnvironmentVariable("PIDS"), child.Id.ToString());
                while (!File.Exists(marker)) Thread.Sleep(1);
            }
            return 0;
        }
        if (args.Length > 0 && args[0] == "--child") {
            string marker = Path.Combine(Environment.GetEnvironmentVariable("PIDS"), Process.GetCurrentProcess().Id.ToString());
            File.WriteAllText(marker + ".tmp", "child");
            File.Move(marker + ".tmp", marker);
            if (Environment.GetEnvironmentVariable("INJECT_MODE") == "stale") {
                while (!File.Exists(Environment.GetEnvironmentVariable("RELEASE_CHILD"))) Thread.Sleep(1);
                return 0;
            }
            Thread.Sleep(60000); return 0;
        }
        if (args.Length > 0 && args[0] == "-NoProfile")
            stage = Array.IndexOf(args, "-Command") >= 0 ? "uv-install" : "uv-self";
        if (args.Length > 1 && args[0] == "python" && args[1] == "install")
            stage = Array.IndexOf(args, "--upgrade") >= 0 ? "python-upgrade" : "python-install";
        File.AppendAllText(Environment.GetEnvironmentVariable("CALLS"), stage + "\n");
        if (args.Length > 1 && args[0] == "python" && args[1] == "dir")
            Console.WriteLine(Environment.GetEnvironmentVariable("PYTHON_ROOT"));
        if (args.Length > 1 && args[0] == "python" && args[1] == "find") {
            if (Environment.GetEnvironmentVariable("INJECT_STAGE") == "python-install") return 2;
            if (Environment.GetEnvironmentVariable("INJECT_STAGE") == "probe") stage = "probe";
            else Console.WriteLine(Environment.GetEnvironmentVariable("PYTHON_PATH"));
        }
        if (stage != Environment.GetEnvironmentVariable("INJECT_STAGE")) return 0;
        if (Environment.GetEnvironmentVariable("INJECT_MODE") == "exit") return 17;
        if (Environment.GetEnvironmentVariable("INJECT_MODE") == "unlinked") {
            using (Process middle = Process.Start(new ProcessStartInfo(self, "--middle") { UseShellExecute=false })) {
                middle.WaitForExit();
            }
            File.WriteAllText(Path.Combine(Environment.GetEnvironmentVariable("PIDS"),
                Process.GetCurrentProcess().Id.ToString()), "parent");
            string ready = Environment.GetEnvironmentVariable("TREE_READY");
            File.WriteAllText(ready + ".tmp", "ready");
            File.Move(ready + ".tmp", ready);
            Thread.Sleep(60000); return 0;
        }
        using (Process child = Process.Start(new ProcessStartInfo(self, "--child") { UseShellExecute=false })) {
            File.WriteAllText(Path.Combine(Environment.GetEnvironmentVariable("PIDS"),
                Process.GetCurrentProcess().Id.ToString()), "parent");
            string marker = Path.Combine(Environment.GetEnvironmentVariable("PIDS"), child.Id.ToString());
            while (!File.Exists(marker)) Thread.Sleep(1);
            string ready = Environment.GetEnvironmentVariable("TREE_READY");
            File.WriteAllText(ready + ".tmp", "ready");
            File.Move(ready + ".tmp", ready);
            if (Environment.GetEnvironmentVariable("INJECT_MODE") == "orphan") {
                return 17;
            }
            Thread.Sleep(60000);
        }
        return 0;
    }
}
"""


@pytest.fixture(name="native_program", scope="module")
def _native_program(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    if os.name != "nt" or _PS is None:
        pytest.skip("Win32ネイティブ実行体とWindows PowerShellが必要")
    root = tmp_path_factory.mktemp("bootstrap-native")
    output = root / "stub.exe"
    build = root / "build.ps1"
    build.write_text(
        "Add-Type -OutputAssembly $env:STUB_OUTPUT -OutputType ConsoleApplication -TypeDefinition @'\n"
        + _NATIVE_SOURCE
        + "\n'@\n",
        encoding="utf-8-sig",
    )
    environment = os.environ.copy()
    environment["STUB_OUTPUT"] = str(output)
    result = subprocess.run(
        [str(_PS), "-NoProfile", "-File", str(build)],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return output


@contextlib.contextmanager
def _owned_native_pids(directory: pathlib.Path, executable: pathlib.Path) -> Generator[None]:
    try:
        yield
    finally:
        for marker in directory.iterdir():
            if not marker.name.isdecimal():
                continue
            with contextlib.suppress(psutil.NoSuchProcess):
                process = psutil.Process(int(marker.name))
                if pathlib.Path(process.exe()).resolve() in {executable.resolve(), directory.parent / "powershell-stub.exe"}:
                    process.kill()
                    process.wait()


def _run_stage(
    tmp_path: pathlib.Path, body: str, *, timeout: float = 30, encoding: str | None = None
) -> subprocess.CompletedProcess[str]:
    if _PS is None:
        pytest.skip("PowerShellが必要")
    script = tmp_path / "stage.ps1"
    stage = str(_ROOT / "libexec/update_stage.ps1").replace("'", "''")
    script.write_text(
        f". '{stage}'\n"
        "$script:bootstrapFailures=@(); $script:lastStageOutput=''; "
        "function Write-UpdateError { param($Message) [Console]::Error.WriteLine($Message) }\n" + body,
        encoding="utf-8-sig",
    )
    try:
        return subprocess.run(
            [str(_PS), "-NoProfile", "-File", str(script)],
            capture_output=True,
            # Windows PowerShell 5.1は標準エラーをコンソールのコードページ（日本語環境ではcp932）で書く。
            # 厳密なUTF-8復号では読み取りスレッドが例外で止まり、stderrがNoneになって失敗の診断を失う。
            # pyfltr: allow-comment(外部制約)
            encoding=encoding or ("oem" if os.name == "nt" else "utf-8"),
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout.decode("utf-8", errors="replace") if isinstance(error.stdout, bytes) else error.stdout
        stderr = error.stderr.decode("utf-8", errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        calls = tmp_path / "calls"
        pids = tmp_path / "pids"
        raise AssertionError(
            f"PowerShellが{error.timeout}秒で時間切れ: {script}\nstdout:\n{stdout}\nstderr:\n{stderr}\n"
            f"native calls:\n{calls.read_text(encoding='utf-8') if calls.exists() else '(未到達)'}\n"
            f"TREE_READY={(tmp_path / 'ready').exists()}、"
            f"所有PID={[path.name for path in pids.iterdir()] if pids.exists() else []}"
        ) from error


def test_stage_timeout_diagnostic_preserves_outputs_and_owned_targets(tmp_path, monkeypatch):
    monkeypatch.setattr(importlib.import_module(__name__), "_PS", pathlib.Path("powershell.exe"))
    (tmp_path / "calls").write_text("observed-native-call\n", encoding="utf-8")
    (tmp_path / "pids").mkdir()
    (tmp_path / "pids/123").write_text("child", encoding="utf-8")

    def fail_run(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("PowerShell", 30, output=b"probe-output", stderr=b"before-stop")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(AssertionError) as failure:
        _run_stage(tmp_path, "")
    diagnostic = str(failure.value)
    assert all(value in diagnostic for value in ("probe-output", "before-stop", "observed-native-call", "123"))
    assert "TREE_READY=False" in diagnostic


@pytest.mark.linux_vm
def test_stage_classification(tmp_path: pathlib.Path) -> None:
    result = _run_stage(
        tmp_path,
        "$p=New-Object PSObject; $p | Add-Member ScriptMethod Dispose {}; "
        "$cases=@(@('continue',$false,17,$false),@('abort',$false,17,$true),"
        "@('abort',$true,17,$false),@('abort',$false,0,$false)); "
        "foreach ($case in $cases) { "
        "$script:bootstrapFailures=@(); $failed=$false; $code=$null; "
        "try { $code=Invoke-UpdateStage test $case[0] 1 unused @() -Probe:$case[1] "
        "-Start {$p} -Wait {$true} -Stop {} -Output {' probe '} -Diagnostic {''} -ExitCode {$case[2]} } "
        "catch { $failed=$true }; "
        "if ($failed -ne $case[3]) {throw 'classification'}; "
        "if (-not $failed -and $code -ne $case[2]) {throw 'code'}; "
        "if ($script:bootstrapFailures.Count -ne [int]($case[2] -ne 0)) {throw 'failures'}; "
        "if ($case[1] -and $script:lastStageOutput -ne 'probe') {throw 'output'} }",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.linux_vm
def test_stage_timeout_and_unknown_ownership(tmp_path: pathlib.Path) -> None:
    result = _run_stage(
        tmp_path,
        "$p=New-Object PSObject; $p | Add-Member ScriptMethod Dispose {}; "
        "$code=Invoke-UpdateStage test continue 1 unused @() -Start { $p } -Wait { $false } -Stop {} -Output {''}; "
        "if ($code -ne 124) { throw 'timeout' }; "
        "try { Invoke-UpdateStage test continue 1 unused @() -Start { $p } -Wait { $true } "
        "-ExitCode {0} -Stop {throw 'unknown'}; throw 'not propagated' } "
        "catch [System.TimeoutException] { exit 0 }",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.linux_vm
def test_install_stage_retries_once_only_after_recoverable_failure(tmp_path: pathlib.Path) -> None:
    result = _run_stage(
        tmp_path,
        "$script:calls=0; "
        "$code=Invoke-UpdateInstallStage test 1 unused @() -RunStage { "
        "$script:calls++; if ($script:calls -eq 1) { throw 'exit 17' }; return 0 }; "
        "if ($code -ne 0 -or $script:calls -ne 2) { throw 'retry' }; "
        "$script:calls=0; $caught=$false; "
        "try { Invoke-UpdateInstallStage test 1 unused @() -RunStage { "
        "$script:calls++; throw [System.TimeoutException]::new('Job') } } "
        "catch [System.TimeoutException] { $caught=$true }; "
        "if (-not $caught -or $script:calls -ne 1) { throw 'ownership' }",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.linux_vm
def test_install_stage_does_not_retry_if_stop_and_dispose_fail(tmp_path: pathlib.Path) -> None:
    result = _run_stage(
        tmp_path,
        "$script:calls=0; $p=New-Object PSObject; "
        "$p | Add-Member ScriptMethod Dispose { throw 'dispose-failure' }; "
        "try { Invoke-UpdateInstallStage test 1 unused @() -RunStage { "
        "$script:calls++; Invoke-UpdateStage test abort 1 unused @() "
        "-Start { $p } -Wait { $true } -ExitCode {0} -Stop {throw 'stop-failure'} }; "
        "throw 'not propagated' } catch [System.TimeoutException] { "
        "if ($_.Exception.Message -notmatch 'stop-failure' -or "
        "$_.Exception.Message -notmatch 'dispose-failure' -or $script:calls -ne 1) { throw } }",
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.windows
@pytest.mark.parametrize("mode", ["timeout", "orphan", "unlinked"])
def test_stage_native_job_reaps_tree(
    tmp_path: pathlib.Path, native_program: pathlib.Path, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    pids.mkdir()
    for key, value in {
        "PIDS": str(pids),
        "CALLS": str(tmp_path / "calls"),
        "INJECT_STAGE": "uv-self",
        "INJECT_MODE": mode,
        "TREE_READY": str(tmp_path / "ready"),
    }.items():
        monkeypatch.setenv(key, value)
    native = str(native_program).replace("'", "''")
    with _owned_native_pids(pids, native_program):
        result = _run_stage(
            tmp_path,
            "$fixedNow=[DateTime]::UtcNow; "
            f"$code=Invoke-UpdateStage test continue 2 '{native}' @('-NoProfile') -Probe -Clock {{$fixedNow}} "
            "-Wait { param($p,$ms) $readyDeadline=[DateTime]::UtcNow.AddSeconds(20); "
            "while (-not (Test-Path -LiteralPath $env:TREE_READY)) { "
            "if ([DateTime]::UtcNow -ge $readyDeadline) { throw [System.TimeoutException]::new("
            '"TREE_READY未到達: ${env:PIDS}") }; '
            "if ($p.Wait(20) -and -not (Test-Path -LiteralPath $env:TREE_READY)) { "
            'throw "準備前に起点終了: ${env:PIDS}" } }; '
            "$p.Wait($ms) }; "
            "if ($code -notin @(17,124)) {throw 'exit'}",
            timeout=45,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(marker.read_text() == "child" for marker in pids.iterdir())
        assert all(not psutil.pid_exists(int(marker.name)) for marker in pids.iterdir())


@pytest.mark.windows
@pytest.mark.parametrize("missing_python", [False, True])
def test_bootstrap_entry_prepares_python(
    tmp_path: pathlib.Path, native_program: pathlib.Path, monkeypatch: pytest.MonkeyPatch, missing_python: bool
) -> None:
    bootstrap = str(_ROOT / "libexec/update_bootstrap.ps1").replace("'", "''")
    monkeypatch.setenv("CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("PYTHON_PATH", "managed-python")
    monkeypatch.setenv("INJECT_STAGE", "python-install" if missing_python else "none")
    monkeypatch.setenv("INJECT_MODE", "exit")
    result = _run_stage(
        tmp_path,
        f"& '{bootstrap}' '{str(native_program).replace(chr(39), chr(39) * 2)}' -PrepareOnly -PrintPython; exit $LASTEXITCODE",
        encoding="utf-8",
    )
    if missing_python:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "管理Pythonの導入: uvキャッシュの整理中は待つ場合があります。Ctrl+Cで中断できます。" in result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "managed-python"


_EXACT_PYTHON_STAGE = r"""
$script:stageInterrupted = $false
function Write-UpdateError { param($Message) [Console]::Error.WriteLine($Message) }
function Invoke-UpdateStage {
    param($Name,$Classification,$Seconds,$Program,$Arguments,[switch]$Probe,[scriptblock]$Run)
    $call = $Arguments -join ' '
    Add-Content -LiteralPath $env:CALLS -Value $call
    switch -Wildcard ($call) {
        'python dir' { $script:lastStageOutput = $env:PYTHON_ROOT }
        'python list *--only-downloads*' { $script:lastStageOutput = '[{"key":"cpython-3.15.2-windows-x86_64-none"}]' }
        'python list *--only-installed*' {
            $script:lastStageOutput = if ($env:CASE -eq 'missing') { '[]' } else {
                ConvertTo-Json -InputObject @(@{key='cpython-3.15.2-windows-x86_64-none';path=$env:PYTHON_PROBE_PATH}) -Compress
            }
        }
        'python install cpython-3.15.2' {
            $script:bootstrapFailures += @{title=$Name; detail='exit=1'; saved=$false}
            [Console]::Error.WriteLine('failed to remove directory: Access denied (os error 5)')
            return 1
        }
        'python find *3.15' { $script:lastStageOutput = $env:PYTHON_RUNTIME_PATH }
    }
    return 0
}
"""


def _run_exact_python_bootstrap(
    monkeypatch: pytest.MonkeyPatch, bootstrap: pathlib.Path, uv: pathlib.Path, environment: Mapping[str, object]
) -> subprocess.CompletedProcess[str]:
    for key, value in environment.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", raising=False)
    assert _PS is not None
    return subprocess.run(
        [str(_PS), "-NoProfile", "-File", str(bootstrap), str(uv), "-PrintPython"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellがない")
@pytest.mark.parametrize("probe", ["ready", "missing", "alias"])
def test_bootstrap_does_not_reinstall_resolvable_exact_python(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    bootstrap = tmp_path / "update_bootstrap.ps1"
    shutil.copyfile(_ROOT / "libexec/update_bootstrap.ps1", bootstrap)
    (tmp_path / "locking_process.ps1").write_text(
        "function Get-CimInstance {}\nfunction Get-PytoolsEnvLockingProcess {}\nfunction Invoke-PytoolsMediaRemoteStop {}\n",
        encoding="utf-8-sig",
    )
    (tmp_path / "desktop_commander_mcp.ps1").write_text(
        "function Invoke-DesktopCommanderMcpStop { @() }\nfunction Invoke-DesktopCommanderMcpStart { @() }\n",
        encoding="utf-8-sig",
    )
    shutil.copyfile(_ROOT / "libexec/update_stopped.ps1", tmp_path / "update_stopped.ps1")
    shutil.copyfile(_ROOT / "libexec/atk_serve_service.ps1", tmp_path / "atk_serve_service.ps1")
    (tmp_path / "update_stage.ps1").write_text(_EXACT_PYTHON_STAGE, encoding="utf-8-sig")
    uv = tmp_path / "uv-stub"
    uv.touch()
    python_root = tmp_path / "managed"
    installed = python_root / "cpython-3.15.2-windows-x86_64-none" / "python.exe"
    installed.parent.mkdir(parents=True)
    if probe != "missing":
        installed.touch()
    read_path = installed if probe != "alias" else tmp_path / "python.exe"
    last_path = installed if probe == "ready" else tmp_path / "previous-python.exe"
    report = tmp_path / "report.json"
    calls = tmp_path / "calls"
    environment = {
        "CALLS": calls,
        "CASE": probe,
        "LOCALAPPDATA": tmp_path,
        "PYTHON_ROOT": python_root,
        "PYTHON_PROBE_PATH": read_path,
        "PYTHON_RUNTIME_PATH": last_path,
        "UPDATE_DOTFILES_BOOTSTRAP_REPORT": report,
    }
    result = _run_exact_python_bootstrap(monkeypatch, bootstrap, uv, environment)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(last_path)
    operations = calls.read_text(encoding="utf-8-sig").splitlines()
    assert operations[-1] == "python find --no-cache 3.15"
    for source in ("--only-downloads", "--only-installed"):
        assert f"python list cpython-3.15 {source} --managed-python --no-cache --output-format json" in operations
    assert not any(operation.startswith("python find") and "3.15.2" in operation for operation in operations)
    assert ("python install cpython-3.15.2" in operations) == (probe != "ready")
    if probe == "ready":
        assert not report.exists()
        assert "os error 5" not in result.stderr
    else:
        assert json.loads(report.read_text(encoding="utf-8-sig"))[0]["detail"] == "exit=1"
        assert "os error 5" in result.stderr


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellがない")
def test_report_only_recovers_diagnostic_when_runtime_did_not_start(tmp_path: pathlib.Path) -> None:
    directory = tmp_path / "agent-toolkit"
    directory.mkdir()
    report = directory / "update-bootstrap-11-22.json"
    log = directory / "uv-管理Pythonの更新-failed.log"
    log.write_text("診断の本文", encoding="utf-8")
    item = {"title": "管理Pythonの更新", "detail": "exit=17", "saved": True}
    report.write_text(json.dumps([item, item]), encoding="utf-8")
    assert _PS is not None
    result = subprocess.run(
        [_PS, "-NoProfile", "-File", str(_ROOT / "libexec/update_bootstrap.ps1"), "unused", "-ReportOnly"],
        env={**os.environ, "LOCALAPPDATA": str(tmp_path), "UPDATE_DOTFILES_BOOTSTRAP_REPORT": str(report)},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.count(str(log)) == 1
    assert log.read_text(encoding="utf-8") == "診断の本文"
    assert not report.exists()


@pytest.mark.linux_vm
def test_stage_continued_failure_reaches_update_result(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(_ROOT / "libexec"))
    runtime = importlib.import_module("update_dotfiles_runtime")
    report = tmp_path / "update-bootstrap-1-1.json"
    monkeypatch.setenv("UPDATE_DOTFILES_BOOTSTRAP_REPORT", str(report))
    result = _run_stage(
        tmp_path,
        "$p=New-Object PSObject; $p | Add-Member ScriptMethod Dispose {}; "
        "$null=Invoke-UpdateStage test continue 1 unused @() -Start {$p} -Wait {$true} -ExitCode {17} -Stop {} -Output {''}; "
        "ConvertTo-Json -InputObject @($script:bootstrapFailures) -Compress | "
        "Set-Content -LiteralPath $env:UPDATE_DOTFILES_BOOTSTRAP_REPORT -Encoding UTF8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setattr(runtime, "current_run_id", "bootstrap-test")
    monkeypatch.setattr(runtime, "continued_failures", [])
    monkeypatch.setattr(runtime, "current_stage_title", None)
    monkeypatch.setattr(runtime, "last_stderr_tail", None)
    monkeypatch.setattr(runtime, "LOG_PATH", tmp_path / "update.log")
    monkeypatch.setattr(runtime.sync_report, "REPORT_PATH", tmp_path / "sync-report.json")
    monkeypatch.setattr(runtime.update_dotfiles_report, "report", lambda *_args: None)
    assert runtime.finish(0) == 1
    assert not report.exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellがない")
@pytest.mark.parametrize("outcome", ["success", "failure", "interrupted"])
def test_bootstrap_keeps_desktop_commander_running(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    bootstrap = tmp_path / "update_bootstrap.ps1"
    shutil.copyfile(_ROOT / "libexec/update_bootstrap.ps1", bootstrap)
    (tmp_path / "locking_process.ps1").write_text("function Get-PytoolsEnvLockingProcess {}\n", encoding="utf-8-sig")
    (tmp_path / "desktop_commander_mcp.ps1").write_text(
        "function Invoke-DesktopCommanderMcpStop {\n"
        "    param($Errors)\n"
        "    if ($env:OUTCOME -eq 'partial') { $Errors.Add('McpAuthProxy: missing time') }\n"
        "    Add-Content -LiteralPath $env:CALLS -Value 'stop'; @('DesktopCommanderBridge')\n}\n",
        encoding="utf-8-sig",
    )
    shutil.copyfile(_ROOT / "libexec/atk_serve_service.ps1", tmp_path / "atk_serve_service.ps1")
    (tmp_path / "update_stopped.ps1").write_text(
        (_ROOT / "libexec/update_stopped.ps1").read_text(encoding="utf-8-sig") + "\nfunction Test-DesktopCommanderMcpRole {\n"
        "    if ($env:OUTCOME -eq 'role-error') { throw 'role failure' }; $env:OUTCOME -ne 'no-role' }\n"
        + "function Invoke-UpdateStoppedResume {\n"
        "    Add-Content -LiteralPath $env:CALLS -Value 'resume'\n"
        "    [pscustomobject]@{ Resumed = @('DesktopCommanderBridge'); Failures = @(); Busy = $false }\n}\n",
        encoding="utf-8-sig",
    )
    (tmp_path / "update_stage.ps1").write_text(
        r"""
$script:stageInterrupted = $false
function Write-UpdateError { param($Message) [Console]::Error.WriteLine($Message) }
function Invoke-UpdateStage {
    param($Name,$Classification,$Seconds,$Program,$Arguments,[switch]$Probe,[scriptblock]$Run)
    Add-Content -LiteralPath $env:CALLS -Value ($Arguments -join ' ')
    if ($env:OUTCOME -eq 'interrupted') { $script:stageInterrupted = $true; throw 'interrupted' }
    if ($env:OUTCOME -eq 'failure') { return 2 }
    $script:lastStageOutput = 'managed-python'
    return 0
}
function Invoke-UpdateInstallStage {
    param($Name,$Seconds,$Program,$Arguments)
    Add-Content -LiteralPath $env:CALLS -Value ($Arguments -join ' ')
}
""",
        encoding="utf-8-sig",
    )
    uv = tmp_path / "uv-stub"
    uv.touch()
    calls = tmp_path / "calls"
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("OUTCOME", outcome)
    monkeypatch.delenv("UPDATE_DOTFILES_BOOTSTRAP_REPORT", raising=False)
    assert _PS is not None
    result = subprocess.run(
        [str(_PS), "-NoProfile", "-File", str(bootstrap), str(uv), "-PrepareOnly"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    operations = calls.read_text(encoding="utf-8-sig").splitlines()
    assert operations[0] == "python find --no-cache 3.15"
    assert "stop" not in operations
    if outcome == "success":
        assert result.returncode == 0, result.stderr
        assert "resume" not in operations
    else:
        assert result.returncode == (1 if outcome == "failure" else 130), result.stderr
        assert operations[-1] == "resume"
        assert "DesktopCommanderBridgeを再開しました" in result.stderr


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellがない")
def test_bootstrap_marks_media_remote_before_stop_and_leaves_restart_to_common_resume(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap = tmp_path / "update_bootstrap.ps1"
    shutil.copyfile(_ROOT / "libexec/update_bootstrap.ps1", bootstrap)
    shutil.copyfile(_ROOT / "libexec/update_stopped.ps1", tmp_path / "update_stopped.ps1")
    shutil.copyfile(_ROOT / "libexec/atk_serve_service.ps1", tmp_path / "atk_serve_service.ps1")
    (tmp_path / "locking_process.ps1").write_text(
        "function Get-CimInstance {}\n"
        "function Get-PytoolsEnvLockingProcess {\n"
        "    [pscustomobject]@{ IsMediaRemote = $true; ExecutablePath = 'media.exe'\n"
        "        Name = 'dotfiles-media-remote.exe'; ProcessId = 1 }\n}\n"
        "function Invoke-PytoolsMediaRemoteStop {\n"
        "    $marker = Join-Path $env:LOCALAPPDATA 'dotfiles\\update-stopped\\media-remote'\n"
        '    Add-Content -LiteralPath $env:CALLS -Value "stop marked=$(Test-Path -LiteralPath $marker)"\n}\n',
        encoding="utf-8-sig",
    )
    (tmp_path / "desktop_commander_mcp.ps1").write_text(
        "function Invoke-DesktopCommanderMcpStop { @() }\nfunction Invoke-DesktopCommanderMcpStart { @() }\n",
        encoding="utf-8-sig",
    )
    (tmp_path / "update_stage.ps1").write_text(_EXACT_PYTHON_STAGE, encoding="utf-8-sig")
    uv = tmp_path / "uv-stub"
    uv.touch()
    python_root = tmp_path / "managed"
    calls = tmp_path / "calls"
    environment = {
        "CALLS": calls,
        "CASE": "missing",
        "LOCALAPPDATA": tmp_path,
        "PYTHON_ROOT": python_root,
        "PYTHON_PROBE_PATH": tmp_path / "missing.exe",
        "PYTHON_RUNTIME_PATH": tmp_path / "previous-python.exe",
        "UPDATE_DOTFILES_BOOTSTRAP_REPORT": tmp_path / "report.json",
    }
    result = _run_exact_python_bootstrap(monkeypatch, bootstrap, uv, environment)
    assert result.returncode == 0, result.stderr
    operations = calls.read_text(encoding="utf-8-sig").splitlines()
    assert operations.index("stop marked=True") < operations.index("python install cpython-3.15.2")
    assert "tool dir" not in operations
    assert (tmp_path / "dotfiles" / "update-stopped" / "media-remote").exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(_PS is None, reason="PowerShellがない")
@pytest.mark.parametrize("case", ["resumed", "other-process", "stopped-by-user"])
def test_bootstrap_stops_atk_serve_only_while_python_is_replaced(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    for name in ("update_bootstrap.ps1", "update_stopped.ps1", "atk_serve_service.ps1"):
        shutil.copyfile(_ROOT / "libexec" / name, tmp_path / name)
    serve = tmp_path / "agent-toolkit" / "serve"
    serve.mkdir(parents=True)
    (serve / "service.json").write_text(json.dumps({"pid": 10, "started": 0, "service": True}), encoding="utf-8")
    (tmp_path / "locking_process.ps1").write_text(
        r"""
$script:table = @(
    @(10, 1, 'pythonw.exe C:\dotfiles\serve_windows_service.py'),
    @(11, 10, 'python.exe C:\dotfiles\atk.py serve'),
    @(12, 11, 'python.exe C:\dotfiles\atk.py serve'),
    @(20, 1, 'python.exe other.py')
)
function Get-CimInstance {
    param($Class, $Filter, $OperationTimeoutSec)
    $stopped = Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'agent-toolkit\serve\service-stopped')
    foreach ($row in $script:table) {
        if ($stopped -and $row[0] -ne 20) { continue }
        if ($Filter -and $Filter -ne "ProcessId=$($row[0])") { continue }
        [pscustomobject]@{ ProcessId = $row[0]; ParentProcessId = $row[1]; CommandLine = $row[2]; Name = 'python.exe'
            CreationDate = [DateTime]::new(2026, 1, 1); IsMediaRemote = $false
            ExecutablePath = 'C:\managed\cpython-3.15-windows-x86_64-none\python.exe' }
    }
}
function Get-PytoolsEnvLockingProcess {
    Get-CimInstance | Where-Object { $_.ProcessId -eq 12 -or ($_.ProcessId -eq 20 -and $env:OTHER -eq '1') }
}
function Format-LockingProcessDetail { param($Processes) ($Processes | ForEach-Object { $_.ProcessId }) -join ',' }
function Invoke-PytoolsMediaRemoteStop {
    param($Processes)
    if ($env:USER_STOP -eq '1') {
        [IO.File]::WriteAllText((Join-Path $env:LOCALAPPDATA 'agent-toolkit\serve\service-stopped'), 'user')
    }
}
$script:requests = 0
function Start-ScheduledTask {
    param($TaskName, $TaskPath)
    $script:requests++
    Add-Content -LiteralPath $env:CALLS -Value "start $TaskName $script:requests"
    if ($script:requests -eq 2) {
        Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'agent-toolkit\serve\service-stopped')
    }
}
""",
        encoding="utf-8-sig",
    )
    stage = _EXACT_PYTHON_STAGE.replace(
        "Add-Content -LiteralPath $env:CALLS -Value $call",
        r"""Add-Content -LiteralPath $env:CALLS -Value $call
    $stopped = Join-Path $env:LOCALAPPDATA 'agent-toolkit\serve\service-stopped'
    if ($call -like 'python install *' -and (Test-Path -LiteralPath $stopped)) {
        Add-Content -LiteralPath $env:CALLS -Value 'installing while stopped'
    }""",
    )
    (tmp_path / "update_stage.ps1").write_text(stage, encoding="utf-8-sig")
    uv = tmp_path / "uv-stub"
    uv.touch()
    calls = tmp_path / "calls"
    environment = {
        "CALLS": calls,
        "CASE": "missing",
        "OTHER": int(case == "other-process"),
        "USER_STOP": int(case == "stopped-by-user"),
        "LOCALAPPDATA": tmp_path,
        "PYTHON_ROOT": tmp_path / "managed",
        "PYTHON_PROBE_PATH": tmp_path / "missing.exe",
        "PYTHON_RUNTIME_PATH": tmp_path / "previous-python.exe",
        "UPDATE_DOTFILES_BOOTSTRAP_REPORT": tmp_path / "report.json",
    }
    result = _run_exact_python_bootstrap(monkeypatch, tmp_path / "update_bootstrap.ps1", uv, environment)
    assert result.returncode == 0, result.stderr
    operations = calls.read_text(encoding="utf-8-sig").splitlines()
    if case == "other-process":
        assert "20" in result.stderr and "python install cpython-3.15.2" not in operations
        assert not any(operation.startswith("start") for operation in operations)
    elif case == "stopped-by-user":
        assert "installing while stopped" in operations
        assert not any(operation.startswith("start") for operation in operations)
        assert (serve / "service-stopped").read_text(encoding="utf-8") == "user"
    else:
        order = ("installing while stopped", "start atk-serve 1", "start atk-serve 2", "python find --no-cache 3.15")
        assert [operation for operation in operations if operation in order] == list(order)
        assert not (serve / "service-stopped").exists()
    assert not (tmp_path / "dotfiles" / "update-stopped" / "atk-serve").exists()


@pytest.mark.linux_vm
@pytest.mark.skipif(os.name == "nt" or _PS is None, reason="POSIXの代役でpowershell.exeの起動を受けるPowerShellが必要")
def test_bootstrap_installs_and_reinstalls_uv_as_managed_install(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    libexec = tmp_path / "libexec"
    shutil.copytree(_ROOT / "libexec", libexec, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    (libexec / "update_stage_job.ps1").write_text(
        POSIX_UPDATE_STAGE_JOB
        + """
function Start-OwnedUpdateStageProcess {
    param([string]$Program, [string[]]$Arguments, [bool]$Probe, [IO.TextWriter]$Diagnostics)
    $quoted = @($Arguments | ForEach-Object { '"' + $_.Replace('"', '\\"') + '"' }) -join ' '
    return [UpdateStageJob]::new($Program, $quoted, $Probe, $Diagnostics)
}
""",
        encoding="utf-8-sig",
    )
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    prepared = tmp_path / "uv-prepared"
    prepared.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '"self update") echo "but the standalone installer was used to install uv to old" >&2; exit 2;;\n'
        '"python find") echo managed-python;;\n'
        "esac\n",
        encoding="utf-8",
    )
    prepared.chmod(0o755)
    # 公式インストーラーの取得だけを差し替え、導入のコマンドは実物を実行する。 pyfltr: allow-comment(外部制約)
    installer = (
        'Copy-Item $env:PREPARED_UV $env:UV_INSTALL_DIR/uv; Add-Content $env:CALLS "unmanaged=$env:UV_UNMANAGED_INSTALL"'
    )
    program = uv.parent / "powershell.exe"
    program.write_text(
        "#!/bin/sh\n"
        "for last; do :; done\n"
        "stub='function Invoke-RestMethod { $env:INSTALLER }'\n"
        'case " $* " in\n'
        f'*" -File "*) exec "{_PS}" -NoProfile -Command "$stub; & \'$UPDATE_UV\' \'$last\'";;\n'
        f'*) exec "{_PS}" -NoProfile -Command "$stub; $last";;\n'
        "esac\n",
        encoding="utf-8",
    )
    program.chmod(0o755)
    calls = tmp_path / "calls"
    for key, value in {
        "CALLS": str(calls),
        "INSTALLER": installer,
        "LOCALAPPDATA": str(tmp_path),
        "PATH": f"{uv.parent}{os.pathsep}{os.environ['PATH']}",
        "PREPARED_UV": str(prepared),
        "UPDATE_UV": str(libexec / "update_uv.ps1"),
        "UV_UNMANAGED_INSTALL": str(tmp_path / "unmanaged"),
    }.items():
        monkeypatch.setenv(key, value)
    result = _run_exact_python_bootstrap(monkeypatch, libexec / "update_bootstrap.ps1", uv, {})
    assert result.returncode == 0, result.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["unmanaged=", "unmanaged="]
    notice = "uvの導入先の記録を現在の実体へそろえるため、公式インストーラーで再導入する。"
    assert result.stderr.count(notice) == 1
    assert (tmp_path / "agent-toolkit/uv-uvの自己更新.log").read_text(encoding="utf-8").count(notice) == 1

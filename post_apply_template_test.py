import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Literal

import pytest

from _test_helpers import POSIX_UPDATE_STAGE_JOB, read_pty_output
from pytools._internal import setup_media_remote

pytestmark = pytest.mark.windows

REPO_ROOT = Path(__file__).resolve().parent
LINUX_TEMPLATE = REPO_ROOT / ".chezmoi-source/run_after_post-apply.sh.tmpl"
WINDOWS_TEMPLATE = REPO_ROOT / ".chezmoi-source/run_after_post-apply-windows.ps1.tmpl"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")


def _read(path: Path) -> str:
    """BOMの有無を許容してテンプレートを読む。"""
    return path.read_text(encoding="utf-8-sig")


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_windows_post_apply_failure_exit_propagates(tmp_path: Path) -> None:
    """post-applyが失敗したとき、Windowsテンプレートの最終分岐も非0で終了する。"""
    powershell = POWERSHELL
    assert powershell is not None
    post_apply = tmp_path / "failing-post-apply.ps1"
    post_apply.write_text("exit 23\n", encoding="utf-8-sig")
    text = _read(WINDOWS_TEMPLATE)
    final_start = text.rindex("$postApplyBin = Join-Path $env:USERPROFILE '.local\\bin\\dotfiles-post-apply.exe'")
    final_block = text[final_start:]
    assignment = final_block.splitlines()[0]
    escaped_path = str(post_apply).replace("'", "''")
    final_block = final_block.replace(assignment, f"$postApplyBin = '{escaped_path}'", 1)

    runner = tmp_path / "run-post-apply.ps1"
    runner.write_text("$originalOutputEncoding = [Console]::OutputEncoding\ntry {\n" + final_block, encoding="utf-8-sig")

    result = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 23, result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1の出力の文字コードはWindowsでだけ観測できる")
def test_windows_template_writes_utf8_when_redirected(tmp_path: Path) -> None:
    """テンプレートが設定する文字コードの下で、リダイレクトしたWrite-Hostの日本語をUTF-8として読める。"""
    text = _read(WINDOWS_TEMPLATE)
    prologue = text[text.index("$originalOutputEncoding = [Console]::OutputEncoding") : text.index("try {")]
    message = "[pytools] 日本語の案内"
    script = tmp_path / "encoding.ps1"
    script.write_text(
        prologue + f"try {{\nWrite-Host '{message}'\n}} finally {{\n[Console]::OutputEncoding = $originalOutputEncoding\n}}\n",
        encoding="utf-8-sig",
    )

    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").strip() == message


def test_windows_template_limits_to_reinstall() -> None:
    """テンプレートはpytoolsの再導入とその前の停止だけを持ち、user.envの反映とmedia-remoteの起動を持たない。

    再導入の要否はpost-applyの`setup_media_remote`工程が環境変数から読むため、変数名をその定義と比べる。
    止めたことは共通の目印で渡し、止める前に書く（停止の後に失敗・中断しても共通の再開が起動し直せるようにするため）。
    pyfltr: allow-comment
    """
    text = _read(WINDOWS_TEMPLATE)

    assert "user.env" not in text
    assert "wscript" not in text
    assert "'serve'" not in text
    assert "launch.vbs" not in text
    assert "Invoke-PytoolsMediaRemoteStop -Processes $restorableProcs" in text
    assert "DOTFILES_MEDIA_REMOTE_STOPPED" not in text
    assert f"$env:{setup_media_remote.REINSTALL_ENV} = " in text
    assert 'libexec/update_stopped.ps1" }}"' in text
    marker = f"Set-UpdateStoppedMarker '{setup_media_remote.STOPPED_MARKER_NAME}'"
    assert text.index(marker) < text.index("Invoke-PytoolsMediaRemoteStop -Processes $restorableProcs")


def test_windows_reinstall_defers_without_stopping_unrestorable_processes() -> None:
    text = _read(WINDOWS_TEMPLATE)

    classification = text.index("$unrestorableProcs += $p")
    guard = text.index("if ($unrestorableProcs.Count -gt 0)")
    stop_loop = text.index("foreach ($p in $restorableProcs)")
    stop_process = text.index("Invoke-PytoolsMediaRemoteStop -Processes $restorableProcs", stop_loop)
    install_guard = text.index("if ($needsReinstall -and -not $reinstallDeferred)")
    install = text.index("Invoke-UpdateStage pytools")
    deferred = text.index("} elseif ($reinstallDeferred) {")

    assert classification < guard < stop_loop < stop_process < install_guard < install < deferred
    assert "$reinstallDeferred = $true" in text[guard:stop_loop]
    assert "$env:DOTFILES_PYTOOLS_INSTALL_STATE = 'deferred'" in text[guard:stop_loop]
    assert "$env:DOTFILES_PYTOOLS_INSTALL_DETAIL" in text[guard:stop_loop]
    assert "Stop-Process" not in text[guard:stop_loop]
    assert "再インストールを次回へ延期" in text[guard:stop_loop]
    assert "導入済みのパッケージで後続処理を継続" in text[deferred:]
    assert "locking_process.ps1" in text
    assert text.count("Get-PytoolsEnvLockingProcess") == 1


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_windows_locking_processes_classify_and_record_restart_state(
    tmp_path: Path,
) -> None:
    powershell = POWERSHELL
    assert powershell is not None
    text = _read(WINDOWS_TEMPLATE)
    prologue = text[text.index("$originalOutputEncoding = [Console]::OutputEncoding") : text.index("try {")]
    output_helper = str(REPO_ROOT / "libexec/uv_output.ps1").replace("'", "''")
    stopped_helper = str(REPO_ROOT / "libexec/update_stopped.ps1").replace("'", "''")
    classifier = (WINDOWS_TEMPLATE.parent.parent / "libexec/locking_process.ps1").read_text(encoding="utf-8-sig")
    start = text.index("if ($needsReinstall) {")
    end = text.index("\n\n# post-apply 配下の出力", start)
    process_handling = text[start:end]

    def write_scenario(
        name: str,
        fixtures: str,
        setup: str,
        body: str,
        result_expression: str,
        unavailable: bool = False,
    ) -> Path:
        script = tmp_path / f"{name}.ps1"
        state = str(tmp_path / "state" / name).replace("'", "''")
        script.write_text(
            """Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
"""
            + prologue
            + setup
            + f"$getCimFails = ${str(unavailable).lower()}\n"
            + """
$stopped = @()
$getCimCalls = 0
$fixtures = @(
"""
            + fixtures
            + """)
function Get-CimInstance {
    [CmdletBinding()]
    param([string] $ClassName, [int] $OperationTimeoutSec)
    $script:getCimCalls += 1
    if ($getCimFails) { throw 'inventory unavailable' }
    return $fixtures
}
function Stop-Process {
    [CmdletBinding()]
    param([int] $Id, [switch] $Force)
    $script:stopped += $Id
}
function Start-Sleep {
    [CmdletBinding()]
    param([int] $Milliseconds)
}
"""
            + f". '{output_helper}'\n$env:LOCALAPPDATA = '{state}'\n"
            + f". '{stopped_helper}'\n"
            + classifier
            + "\nfunction Invoke-PytoolsMediaRemoteStop { param($Processes) "
            "foreach ($p in $Processes) { Stop-Process -Id $p.ProcessId } }\n" + "\n" + body + "\n" + result_expression,
            encoding="utf-8-sig",
        )
        return script

    def write_reinstall_scenario(name: str, fixtures: str, unavailable: bool) -> Path:
        return write_scenario(
            name,
            fixtures,
            """$needsReinstall = $true
$reinstallDeferred = $false
$uvToolDir = 'C:\\tools\\pytools'
$mediaRemoteBin = 'C:\\Users\\test\\.local\\bin\\dotfiles-media-remote.exe'
$env:DOTFILES_PYTOOLS_INSTALL_STATE = ''
$env:DOTFILES_PYTOOLS_INSTALL_DETAIL = ''
""",
            process_handling,
            """[pscustomobject]@{
    Locking = @($lockingProcs | ForEach-Object { $_.ProcessId })
    Restorable = @($restorableProcs | ForEach-Object { $_.ProcessId })
    Unrestorable = @($unrestorableProcs | ForEach-Object { $_.ProcessId })
    Stopped = @($stopped)
    MediaRemoteWasRunning = @(Get-UpdateStoppedName) -contains 'media-remote'
    ReinstallDeferred = $reinstallDeferred
    GetCimCalls = $getCimCalls
} | ConvertTo-Json -Compress
""",
            unavailable=unavailable,
        )

    def run_reinstall_scenarios(
        definitions: dict[str, tuple[str, bool]],
    ) -> dict[str, tuple[dict[str, object], list[str]]]:
        scripts = {name: write_reinstall_scenario(name, *definition) for name, definition in definitions.items()}
        runner = tmp_path / "run-scenarios.ps1"
        runner.write_text(
            "foreach ($path in @("
            + ",".join("'" + str(script).replace("'", "''") + "'" for script in scripts.values())
            + ")) {\n& $path\nWrite-Output '##END'\n}\n",
            encoding="utf-8-sig",
        )
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-File", str(runner)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        assert "更新対象の使用中プロセス:" not in completed.stdout + completed.stderr
        outputs = completed.stdout.split("##END")[:-1]
        assert len(outputs) == len(scripts), completed.stdout + completed.stderr
        results = {}
        for name, output in zip(scripts, outputs, strict=True):
            details = tmp_path / "state" / name / "agent-toolkit/uv-pytools-check.log"
            results[name] = (
                json.loads(output.strip().splitlines()[-1]),
                details.read_text(encoding="utf-8").splitlines()[1:],
            )
        return results

    distributed_fixture = """    [pscustomobject]@{
        ProcessId = 1
        Name = 'DOTFILES-MEDIA-REMOTE.EXE'
        ExecutablePath = 'C:\\USERS\\TEST\\.LOCAL\\BIN\\DOTFILES-MEDIA-REMOTE.EXE'
        CommandLine = 'dotfiles-media-remote.exe serve'
    }
"""

    mixed_fixture = """    [pscustomobject]@{
        ProcessId = 2
        Name = 'pythonw.exe'
        ExecutablePath = 'C:\\tools\\pytools\\Scripts\\pythonw.exe'
        CommandLine = 'pythonw.exe C:\\Users\\test\\.local\\bin\\dotfiles-media-remote.exe serve'
    },
    [pscustomobject]@{
        ProcessId = 3
        Name = 'pythonw.exe'
        ExecutablePath = 'C:\\tools\\pytools\\Scripts\\pythonw.exe'
        CommandLine = 'pythonw.exe -m pytools.media_remote serve'
    },
    [pscustomobject]@{
        ProcessId = 4
        Name = 'unknown.exe'
        ExecutablePath = 'C:\\tools\\pytools\\Scripts\\unknown.exe'
        CommandLine = 'unknown.exe'
    }
"""

    command_line_only_fixture = """    [pscustomobject]@{
        ProcessId = 5
        Name = 'pythonw.exe'
        ExecutablePath = $null
        CommandLine = 'pythonw.exe -m pytools.media_remote serve'
    }
"""

    results = run_reinstall_scenarios(
        {
            "inventory-unavailable": ("", True),
            "distributed-media-remote": (distributed_fixture, False),
            "mixed-locking-processes": (mixed_fixture, False),
            "command-line-only-media-remote": (command_line_only_fixture, False),
            "no-locking-processes": ("", False),
        }
    )
    unavailable, _ = results["inventory-unavailable"]
    assert unavailable["ReinstallDeferred"] is True
    assert not unavailable["Stopped"]

    distributed_exe, distributed_output = results["distributed-media-remote"]
    assert distributed_exe == {
        "Locking": [1],
        "Restorable": [1],
        "Unrestorable": [],
        "Stopped": [1],
        "MediaRemoteWasRunning": True,
        "ReinstallDeferred": False,
        "GetCimCalls": 1,
    }
    assert "  [pytools] 更新対象の使用中プロセス: 候補1件 再起動可1件 再起動不可0件" in distributed_output

    mixed, mixed_output = results["mixed-locking-processes"]
    assert mixed == {
        "Locking": [2, 3, 4],
        "Restorable": [2, 3],
        "Unrestorable": [4],
        "Stopped": [],
        "MediaRemoteWasRunning": False,
        "ReinstallDeferred": True,
        "GetCimCalls": 1,
    }
    assert "  [pytools] 更新対象の使用中プロセス: 候補3件 再起動可2件 再起動不可1件" in mixed_output

    command_line_only, command_line_only_output = results["command-line-only-media-remote"]
    assert command_line_only == {
        "Locking": [5],
        "Restorable": [5],
        "Unrestorable": [],
        "Stopped": [5],
        "MediaRemoteWasRunning": True,
        "ReinstallDeferred": False,
        "GetCimCalls": 1,
    }
    assert "  [pytools] 更新対象の使用中プロセス: 候補1件 再起動可1件 再起動不可0件" in command_line_only_output

    empty, empty_output = results["no-locking-processes"]
    assert empty == {
        "Locking": [],
        "Restorable": [],
        "Unrestorable": [],
        "Stopped": [],
        "MediaRemoteWasRunning": False,
        "ReinstallDeferred": False,
        "GetCimCalls": 1,
    }
    assert empty_output == ["  [pytools] 更新対象の使用中プロセス: 候補0件 再起動可0件 再起動不可0件"]


@pytest.mark.parametrize(
    ("template", "suffix", "pattern"),
    [
        (WINDOWS_TEMPLATE, ".exe", r"^    '([^']+)'$"),
        (LINUX_TEMPLATE, "", r'^    "([^"]+)"$'),
    ],
)
def test_expected_shims_cover_project_scripts(template: Path, suffix: str, pattern: str) -> None:
    completed = subprocess.run(
        [
            "chezmoi",
            "--source",
            str(REPO_ROOT / ".chezmoi-source"),
            "--working-tree",
            str(REPO_ROOT),
            "execute-template",
            "--file",
            str(template),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    scripts = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    expected = {f"{name}{suffix}" for name in scripts}
    actual = set(re.findall(pattern, completed.stdout, flags=re.MULTILINE))
    assert actual == expected


def test_linux_install_failure_preserves_hash_and_continues() -> None:
    """Linux側は更新対象を保持するプロセスを停止せず、成功時だけハッシュを更新する。"""
    text = _read(LINUX_TEMPLATE)
    install = text.index("uv tool install --exclude-newer-package pyfltr2=false --exclude-newer-package pytilpack2=false")
    hash_write = text.index('printf \'%s\' "$current_hash" >"$hash_file"')
    failure = text.index('DOTFILES_PYTOOLS_INSTALL_DETAIL="uv tool install: exit=$install_code"', hash_write)

    assert "プロセスを停止せず" in text[:install]
    assert install < hash_write < failure
    assert 'DOTFILES_PYTOOLS_INSTALL_STATE="failed"' in text[hash_write:failure]
    assert "export DOTFILES_PYTOOLS_INSTALL_STATE DOTFILES_PYTOOLS_INSTALL_DETAIL" in text[failure:]


def _split_runs(marker: re.Pattern[str], text: str) -> list[tuple[str, str, str, str]]:
    runs = []
    position = 0
    for found in marker.finditer(text):
        runs.append((text[position : found.start()], found.group(1), found.group(2), found.group(3)))
        position = found.end()
    return runs


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が必要")
@pytest.mark.parametrize(
    "blocked,upgrade_exit,preview,inventory_error,missing,up_to_date",
    [
        (False, 0, False, False, False, False),
        (False, 17, False, False, False, False),
        (True, 0, False, False, False, False),
        (True, 0, True, False, False, False),
        (False, 17, True, False, False, False),
        (False, 0, False, True, False, False),
        (False, 0, False, "catalog", False, False),
        (False, 17, False, False, True, False),
        (True, 0, False, False, False, True),
        (False, 0, False, False, False, True),
    ],
)
def test_windows_python_bootstrap_process_ownership(
    tmp_path: Path,
    blocked: bool,
    upgrade_exit: int,
    preview: bool,
    inventory_error: bool | Literal["catalog"],
    missing: bool,
    up_to_date: bool,
) -> None:
    log = tmp_path / "calls"
    fake_uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    tool_python = tmp_path / "tools/pytools/Scripts/python.exe"
    tool_python.parent.mkdir(parents=True)
    powershell_stub = tmp_path / "powershell.exe"
    python_root = tmp_path / "managed-python"
    latest = "cpython-3.15.3-windows-x86_64-none"
    older = "cpython-3.15.2-windows-x86_64-none"
    if up_to_date:
        installed_python = python_root / latest / "python.exe"
        installed_python.parent.mkdir(parents=True)
        installed_python.touch()
    versions = (latest, older) if up_to_date else (older, "cpython-3.15.0-windows-x86_64-none")
    environment = os.environ.copy()
    environment.update(
        PATH=str(tmp_path) + os.pathsep + environment["PATH"],
        APPDATA=str(tmp_path / "appdata"),
        LOCALAPPDATA=str(tmp_path / "state"),
        USERPROFILE=str(tmp_path / "home"),
        BOOTSTRAP_ROOT=str(tmp_path),
        BOOTSTRAP_LOG=str(log),
        TOOL_BASE=str(tmp_path / "tools"),
        UPGRADE_EXIT=str(upgrade_exit),
        AGENT_TOOLKIT_PROCESS_LOOP_SESSION="0",
        PREVIEW_PATH="C:\\uv\\python\\cpython-3.15.0a7\\python.exe" if preview else "",
        FIND_EXIT="2" if missing else "0",
        CIM_FAIL="1" if inventory_error is True else "0",
        BOOTSTRAP_IS_WINDOWS="1" if os.name == "nt" else "0",
        BOOTSTRAP_SCRIPT=str(REPO_ROOT / "libexec/update_bootstrap.ps1"),
        BOOTSTRAP_UV=str(fake_uv),
        BOOTSTRAP_BINARY=str(fake_uv),
        UPDATE_DOTFILES_BOOTSTRAP_REPORT=str(tmp_path / "state/agent-toolkit/update-bootstrap-11-22.json"),
        PYTHON_BASE=str(python_root),
        PYTHON_DOWNLOADS=json.dumps([] if inventory_error == "catalog" else [{"key": latest}]),
        PYTHON_INSTALLED=json.dumps([{"key": key, "path": str(python_root / key / "python.exe")} for key in versions]),
    )
    if os.name == "nt":
        # Windows PowerShell 5.1の標準コンパイラーで、実際のWin32プロセスとなる代用品を作る。
        build = tmp_path / "build.ps1"
        build.write_text(
            """Add-Type -OutputAssembly $env:BOOTSTRAP_BINARY -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
public class Program {
    public static int Main(string[] args) {
        Console.OutputEncoding = new System.Text.UTF8Encoding(false);
        string name = Path.GetFileNameWithoutExtension(System.Reflection.Assembly.GetExecutingAssembly().Location);
        string log = Environment.GetEnvironmentVariable("BOOTSTRAP_LOG");
        if (args.Length >= 2 && args[0] == "self" && args[1] == "update") {
            Console.WriteLine("info: Checking for updates..."); return 0;
        }
        if (name == "python") { File.AppendAllText(log, "restart\\n"); return 0; }
        if (args.Length < 2) return 0;
        if (args[0] == "python" && args[1] == "install") {
            Console.Error.WriteLine("Python 3.15 is already on the latest supported patch release");
            File.AppendAllText(log, "install:" + String.Join(" ", args, 2, args.Length - 2) + "\\n");
            return int.Parse(Environment.GetEnvironmentVariable("UPGRADE_EXIT"));
        }
        if (args[0] == "tool" && args[1] == "dir") Console.WriteLine(Environment.GetEnvironmentVariable("TOOL_BASE"));
        if (args[0] == "python" && args[1] == "dir") Console.WriteLine(Environment.GetEnvironmentVariable("PYTHON_BASE"));
        if (args[0] == "python" && args[1] == "list") {
            string list = Array.IndexOf(args, "--only-downloads") >= 0 ? "PYTHON_DOWNLOADS" : "PYTHON_INSTALLED";
            Console.WriteLine(Environment.GetEnvironmentVariable(list));
        }
        if (args[0] == "python" && args[1] == "find") {
            Console.WriteLine(Environment.GetEnvironmentVariable("PREVIEW_PATH"));
            return int.Parse(Environment.GetEnvironmentVariable("FIND_EXIT"));
        }
        return 0;
    }
}
'@
""",
            encoding="utf-8-sig",
        )
        compiled = subprocess.run(
            [str(POWERSHELL), "-NoProfile", "-File", str(build)],
            env=environment,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert compiled.returncode == 0, compiled.stderr + compiled.stdout
        shutil.copy2(fake_uv, tool_python)
        shutil.copy2(fake_uv, powershell_stub)
    else:
        tool_python.write_text('#!/usr/bin/env bash\nprintf "restart\\n" >> "$BOOTSTRAP_LOG"\n', encoding="utf-8")
        tool_python.chmod(0o755)
        fake_uv.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1 $2" == "self update" ]]; then echo "info: Checking for updates..."; exit 0; fi\n'
            'if [[ "$1 $2" == "python install" ]]; then '
            'echo "Python 3.15 is already on the latest supported patch release" >&2; '
            'printf "install:%s\\n" "${*:3}" >> "$BOOTSTRAP_LOG"; exit "$UPGRADE_EXIT"; fi\n'
            'if [[ "$1 $2" == "tool dir" ]]; then printf "%s\\n" "$TOOL_BASE"; fi\n'
            'if [[ "$1 $2" == "python dir" ]]; then printf "%s\\n" "$PYTHON_BASE"; fi\n'
            'if [[ "$1 $2" == "python list" ]]; then\n'
            '  list="$PYTHON_INSTALLED"; [[ " $* " == *" --only-downloads "* ]] && list="$PYTHON_DOWNLOADS"\n'
            '  printf "%s\\n" "$list"\n'
            "fi\n"
            'if [[ "$1 $2" == "python find" ]]; then printf "%s\\n" "$PREVIEW_PATH"; exit "$FIND_EXIT"; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_uv.chmod(0o755)
        powershell_stub.write_text("#!/usr/bin/env bash\necho 'info: Checking for updates...'\n", encoding="utf-8")
        powershell_stub.chmod(0o755)
    installed_uv = Path(environment["USERPROFILE"]) / ".local/bin/uv.exe"
    installed_uv.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fake_uv, installed_uv)
    driver = tmp_path / "driver.ps1"
    commands = (
        ["arbitrary-python", "arbitrary-python", "pytools.media_remote"]
        if blocked and not up_to_date
        else ["arbitrary-python" if blocked else "pytools.media_remote"]
    )
    environment["DEFERRED_STATE"] = str(tmp_path / "state/agent-toolkit/python-upgrade-deferred.txt")
    command_list = ",".join(f"'{command}'" for command in commands)
    # POSIXでWin32 Jobを模擬せず呼ばない。段APIの契約を実native Processで検証し、Windowsでは実Jobを使う。
    posix_stage = POSIX_UPDATE_STAGE_JOB if os.name != "nt" else ""
    driver.write_text(
        posix_stage + "if ($env:BOOTSTRAP_IS_WINDOWS -ne '1') { "
        "New-PSDrive -Name C -PSProvider FileSystem -Root $env:BOOTSTRAP_ROOT | Out-Null }\n"
        "$env:APPDATA = 'C:\\appdata'\n"
        "function global:Join-Path { param([string]$Path,[string]$ChildPath)\n"
        "if ($Path -like 'C:*') { return $Path.TrimEnd('\\') + '\\' + $ChildPath }; "
        "Microsoft.PowerShell.Management\\Join-Path $Path $ChildPath }\n"
        "function global:Get-Process { param([int]$Id) return $null }\n"
        "function global:Get-CimInstance { param([string]$ClassName, [int]$OperationTimeoutSec)\n"
        "if ($env:CIM_FAIL -eq '1') { throw 'inventory unavailable' }\n"
        "foreach ($id in 101,102) { [pscustomobject]@{ ProcessId=$id; ParentProcessId=0; Name='python.exe'; "
        'ExecutablePath="$env:PYTHON_BASE\\cpython-3.15-windows-x86_64-none\\python.exe"; '
        "CommandLine=$global:BootstrapCommand } }\n"
        "}\n"
        'function global:Stop-Process { param([int]$Id,[switch]$Force) Add-Content $env:BOOTSTRAP_LOG "stop:$Id" }\n'
        "Write-Output ('bootstrap powershell: ' + (Get-Command powershell.exe -CommandType Application).Source)\n"
        f"foreach ($command in @({command_list})) {{\n"
        "$global:BootstrapCommand = $command\n"
        "& $env:BOOTSTRAP_SCRIPT $env:BOOTSTRAP_UV\n"
        "$code = $LASTEXITCODE\n"
        # 正常終了時の再開は、更新を終える呼び出し側が引き受ける。 pyfltr: allow-comment
        "if ($code -eq 0) {\n"
        ". (Join-Path (Split-Path $env:BOOTSTRAP_SCRIPT) 'update_stopped.ps1')\n"
        "Write-UpdateStoppedResumeResult (Invoke-UpdateStoppedResume)\n"
        "}\n"
        "$kept = '-'\n"
        "if ([IO.File]::Exists($env:DEFERRED_STATE)) { "
        "$kept = ([IO.File]::ReadAllLines($env:DEFERRED_STATE) | Select-Object -First 1).Trim() }\n"
        '[Console]::Error.WriteLine("##RUN $code $kept $([IO.File]::Exists($env:BOOTSTRAP_LOG))")\n'
        "}\nexit $code\n",
        encoding="utf-8-sig",
    )

    def invoke() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(POWERSHELL), "-NoProfile", "-File", str(driver)],
            env=environment,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )

    deferred = tmp_path / "state/agent-toolkit/python-upgrade-deferred.txt"
    if up_to_date:
        deferred.parent.mkdir(parents=True)
        deferred.write_text("9", encoding="utf-8")
    result = invoke()
    assert result.returncode == (1 if missing else 0), result.stderr + result.stdout
    marker = re.compile(r"##RUN (-?\d+) (\S+) (True|False)\r?\n")
    runs = [(text, int(code), kept, logged == "True") for text, code, kept, logged in _split_runs(marker, result.stderr)]
    assert len(runs) == len(commands), result.stderr
    assert "Checking for updates" not in result.stdout + result.stderr
    assert "Checking for updates" in (deferred.parent / "uv-uvの自己更新.log").read_text(encoding="utf-8")
    if not blocked and not inventory_error and not up_to_date:
        suffix = "-failed" if upgrade_exit else ""
        assert "latest supported patch" not in result.stdout + result.stderr
        assert "latest supported patch" in (deferred.parent / f"uv-管理Pythonの更新{suffix}.log").read_text(encoding="utf-8")
    if not missing:
        payload = Path(environment["UPDATE_DOTFILES_BOOTSTRAP_REPORT"])
        if upgrade_exit or inventory_error:
            failures = json.loads(payload.read_text(encoding="utf-8-sig"))
            assert isinstance(failures, list)
            assert any(item["title"] == "管理Pythonの更新" for item in failures)
        else:
            assert not payload.exists(), result.stdout + result.stderr + payload.read_text(encoding="utf-8-sig")
    if up_to_date:
        assert not log.exists()
        assert "見送り" not in result.stderr, result.stderr
        assert not deferred.exists()
        assert not (deferred.parent / "uv-管理Pythonの更新.log").exists()
    elif blocked:
        (
            (first, _, _, first_logged),
            (second, _, second_state, second_logged),
            (recovered, recovered_code, recovered_state, _),
        ) = runs
        assert not first_logged and not second_logged
        assert "連続1回" in first
        assert "その他 (python.exe, PID=101)" in first and "その他 (python.exe, PID=102)" in first
        assert "arbitrary-python" not in first
        assert ("pre-release" in first) is preview
        assert "連続2回" in second
        assert second_state == "2"
        assert recovered_code == 0, recovered
        assert recovered_state == "-"
        assert log.read_text(encoding="utf-8").splitlines() == ["install:cpython-3.15.3", "restart"]
    elif inventory_error:
        assert not log.exists()
        expected = (
            "導入する管理Python 3.15のバージョンを特定できない" if inventory_error == "catalog" else "inventory unavailable"
        )
        assert expected in result.stderr
    elif not missing:
        assert log.read_text(encoding="utf-8").splitlines() == ["install:cpython-3.15.3", "restart"]
        assert ("pre-release" in result.stderr) is preview


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_locking_process_detail_classifies_kinds_and_hides_command_line(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    script = tmp_path / "classify.ps1"
    script.write_text(
        f". '{REPO_ROOT / 'libexec/locking_process.ps1'}'\n"
        "$secret = 'SECRET_TOKEN_DO_NOT_LEAK'\n"
        "$samples = @(\n"
        "  [pscustomobject]@{ ProcessId=11; Name='pythonw.exe'; "
        'CommandLine="pythonw -m pytools.desktop_commander_mcp bridge --token $secret" },\n'
        "  [pscustomobject]@{ ProcessId=12; Name='pythonw.exe'; "
        'CommandLine="pythonw -m pytools.desktop_commander_mcp proxy --token $secret" },\n'
        "  [pscustomobject]@{ ProcessId=13; Name='pythonw.exe'; "
        'CommandLine="pythonw -m pytools.desktop_commander_mcp.server --token $secret" },\n'
        "  [pscustomobject]@{ ProcessId=14; Name='python.exe'; "
        'CommandLine="python C:\\a\\agent_toolkit\\_agents_server\\service.py $secret" },\n'
        "  [pscustomobject]@{ ProcessId=15; Name='python.exe'; "
        'CommandLine="python C:\\a\\agent-toolkit-agy\\scripts\\launch.py --token $secret" },\n'
        "  [pscustomobject]@{ ProcessId=16; Name='python.exe'; "
        'CommandLine="C:\\remote-helper-uv\\python.exe atk_serve_plans_remote_helper.py serve $secret" },\n'
        "  [pscustomobject]@{ ProcessId=17; Name='python.exe'; "
        'CommandLine="python custom_script.py --token $secret" }\n'
        ")\n"
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        "Format-LockingProcessDetail -Processes $samples\n",
        encoding="utf-8-sig",
    )
    classified = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-File", str(script)],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=15,
    ).stdout.strip()
    assert classified == (
        "DesktopCommanderBridge (pythonw.exe, PID=11), "
        "McpAuthProxy (pythonw.exe, PID=12), "
        "McpAuthProxy (pythonw.exe, PID=13), "
        "agents_server (python.exe, PID=14), "
        "agent-toolkitのlaunch.py (python.exe, PID=15), "
        "atkの遠隔補助 (python.exe, PID=16), "
        "その他 (python.exe, PID=17)"
    )
    assert "SECRET_TOKEN_DO_NOT_LEAK" not in classified


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_update_bootstrap_ignores_other_patch_directory_and_clears_deferred_state(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    log = tmp_path / "uv.log"
    bootstrap_root = tmp_path / "c_root"
    python_base = r"C:\appdata\uv\python"
    deferred = tmp_path / "state/agent-toolkit/python-upgrade-deferred.txt"
    deferred.parent.mkdir(parents=True)
    deferred.write_text("5\nagents_server (python.exe, PID=999)\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / ("uv.cmd" if os.name == "nt" else "uv")
    powershell_stub = bin_dir / ("powershell.cmd" if os.name == "nt" else "powershell.exe")
    if os.name == "nt":
        fake_uv.write_text(
            "@echo off\r\n"
            'if "%1 %2"=="python install" echo install:%3>>"%BOOTSTRAP_LOG%"\r\n'
            'if "%1 %2"=="python dir" echo %PYTHON_BASE%\r\n'
            'if "%1 %2"=="python list" (\r\n'
            '  echo %* | findstr /c:"--only-downloads" >nul && echo %PYTHON_DOWNLOADS% || echo %PYTHON_INSTALLED%\r\n'
            ")\r\n"
            'if "%1 %2"=="python find" echo %PYTHON_BASE%\\cpython-3.15.3-windows-x86_64-none\\python.exe\r\n'
            "exit /b 0\r\n",
            encoding="ascii",
        )
        powershell_stub.write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii")
    else:
        fake_uv.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1 $2" == "python install" ]]; then printf "install:%s\\n" "$3" >> "$BOOTSTRAP_LOG"; fi\n'
            'if [[ "$1 $2" == "python dir" ]]; then printf "%s\\n" "$PYTHON_BASE"; fi\n'
            'if [[ "$1 $2" == "python list" ]]; then\n'
            '  list="$PYTHON_INSTALLED"; [[ " $* " == *" --only-downloads "* ]] && list="$PYTHON_DOWNLOADS"\n'
            '  printf "%s\\n" "$list"\n'
            "fi\n"
            'if [[ "$1 $2" == "python find" ]]; then '
            'printf "%s\\n" "$PYTHON_BASE\\cpython-3.15.3-windows-x86_64-none\\python.exe"; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_uv.chmod(0o755)
        powershell_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        powershell_stub.chmod(0o755)
    driver = tmp_path / "driver.ps1"
    posix_stage = POSIX_UPDATE_STAGE_JOB if os.name != "nt" else ""
    driver.write_text(
        posix_stage + "if ($env:BOOTSTRAP_IS_WINDOWS -ne '1') { "
        "New-PSDrive -Name C -PSProvider FileSystem -Root $env:BOOTSTRAP_ROOT | Out-Null }\n"
        "$env:APPDATA = 'C:\\appdata'\n"
        "function global:Join-Path { param([string]$Path,[string]$ChildPath)\n"
        "if ($Path -like 'C:*') { return $Path.TrimEnd('\\') + '\\' + $ChildPath }; "
        "Microsoft.PowerShell.Management\\Join-Path $Path $ChildPath }\n"
        "function global:Get-CimInstance { param([string]$ClassName, [int]$OperationTimeoutSec)\n"
        "[pscustomobject]@{ ProcessId=201; ParentProcessId=0; Name='python.exe'; "
        'ExecutablePath="$env:PYTHON_BASE\\cpython-3.15.2-windows-x86_64-none\\python.exe"; '
        "CommandLine='C:\\remote-helper-uv\\python.exe atk_serve_plans_remote_helper.py serve' }\n"
        "}\n"
        "& $env:BOOTSTRAP_SCRIPT $env:BOOTSTRAP_UV\n"
        "exit $LASTEXITCODE\n",
        encoding="utf-8-sig",
    )
    environment = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "LOCALAPPDATA": str(tmp_path / "state"),
        "USERPROFILE": str(tmp_path / "home"),
        "BOOTSTRAP_ROOT": str(bootstrap_root),
        "BOOTSTRAP_IS_WINDOWS": "1" if os.name == "nt" else "0",
        "BOOTSTRAP_SCRIPT": str(REPO_ROOT / "libexec/update_bootstrap.ps1"),
        "BOOTSTRAP_UV": str(fake_uv),
        "BOOTSTRAP_LOG": str(log),
        "PYTHON_BASE": python_base,
        "PYTHON_DOWNLOADS": json.dumps([{"key": "cpython-3.15.3-windows-x86_64-none", "path": None}]),
        "PYTHON_INSTALLED": json.dumps(
            [
                {
                    "key": "cpython-3.15.2-windows-x86_64-none",
                    "path": f"{python_base}\\cpython-3.15.2-windows-x86_64-none\\python.exe",
                }
            ]
        ),
    }
    environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", None)
    bootstrap_root.mkdir()
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-File", str(driver)],
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "見送りました" not in result.stderr
    assert "完了できませんでした" not in result.stderr, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["install:cpython-3.15.3"]
    assert not deferred.exists()


_MOUSE_PROMPT_EDITIONS = ("WindowsPowerShell", "PowerShell")
# pwshは起動時に自身の導入先をPATHの先頭へ足すため、偽の実行体は導入処理と同じプロセスでPATHへ置く。  pyfltr: allow-comment
_MOUSE_PROMPT_DRIVER = r"""
param([string]$Installer, [string]$Steps, [string]$Bin)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PATH = $Bin + [IO.Path]::PathSeparator + $env:PATH
$results = foreach ($step in (Get-Content -Raw -LiteralPath $Steps | ConvertFrom-Json)) {
    foreach ($item in $step.env.PSObject.Properties) { Set-Item "Env:$($item.Name)" $item.Value }
    $failed = $false
    try {
        $output = & $Installer -Documents $step.documents 3>&1 | Out-String
    } catch {
        $output = "$_"
        $failed = $true
    }
    $profiles = [ordered]@{}
    foreach ($edition in 'WindowsPowerShell', 'PowerShell') {
        $path = Join-Path (Join-Path $step.documents $edition) 'Microsoft.PowerShell_profile.ps1'
        $profiles[$edition] = if (Test-Path -LiteralPath $path) {
            [Convert]::ToBase64String([IO.File]::ReadAllBytes($path))
        } else { $null }
    }
    [pscustomobject]@{ output = $output; failed = $failed; profiles = $profiles }
}
ConvertTo-Json -InputObject @($results) -Depth 4 -Compress
"""


def _install_mouse_prompt(tmp_path: Path, steps: list[tuple[Path, str, str]]) -> list[dict]:
    assert POWERSHELL is not None
    work = tmp_path / "installer-driver"
    if not work.exists():
        work.mkdir()
        for name in ("powershell", "pwsh"):
            if os.name == "nt":
                (work / f"{name}.cmd").write_text(
                    "@echo off\r\n"
                    'if not "%PSModulePath%"=="%~dp0Modules" (echo PSModulePath) & exit /b 0\r\n'
                    f"if defined PSExecutionPolicyPreference (echo Bypass) else (echo %FAKE_POLICY_{name}%)\r\n"
                    f'if "%FAKE_POLICY_{name}%"=="fail" exit /b 1\r\n',
                    encoding="ascii",
                )
            else:
                fake = work / name
                fake.write_text(
                    '#!/bin/sh\n[ "$PSModulePath" = "$(dirname "$0")/Modules" ] || { echo PSModulePath; exit 0; }\n'
                    f'if [ -n "$PSExecutionPolicyPreference" ]; then echo Bypass; else echo "$FAKE_POLICY_{name}"; fi\n'
                    f'[ "$FAKE_POLICY_{name}" != fail ]\n',
                    encoding="ascii",
                )
                fake.chmod(0o755)
        (work / "driver.ps1").write_text(_MOUSE_PROMPT_DRIVER, encoding="utf-8-sig")
    plan = [
        {"documents": str(documents), "env": {"FAKE_POLICY_powershell": winps, "FAKE_POLICY_pwsh": pwsh}}
        for documents, winps, pwsh in steps
    ]
    (work / "steps.json").write_text(json.dumps(plan), encoding="utf-8")
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(work / "driver.ps1"),
            "-Installer",
            str(REPO_ROOT / "libexec/install_mouse_prompt.ps1"),
            "-Steps",
            str(work / "steps.json"),
            "-Bin",
            str(work),
        ],
        env={**os.environ, "PSExecutionPolicyPreference": "Bypass", "PSModulePath": str(tmp_path / "inherited")},
        capture_output=True,
        check=True,
        timeout=30,
    )
    outcomes = json.loads(result.stdout.decode("utf-8-sig"))
    for outcome in outcomes:
        outcome["profiles"] = {
            edition: None if data is None else base64.b64decode(data) for edition, data in outcome["profiles"].items()
        }
    return outcomes


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_mouse_prompt_preserves_profiles_and_redirected_output(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    template = _read(WINDOWS_TEMPLATE)
    install_index = template.index('joinPath .chezmoi.workingTree "libexec/install_mouse_prompt.ps1"')
    assert install_index < template.index("Invoke-PytoolsMediaRemoteStop")
    helper = Path("AppData/Roaming/dotfiles/mouse_prompt.ps1")
    (tmp_path / helper).parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / ".chezmoi-source" / helper, tmp_path / helper)
    profiles = [tmp_path / edition / "Microsoft.PowerShell_profile.ps1" for edition in _MOUSE_PROMPT_EDITIONS]
    original = 'function prompt { "original" } # 既存'.encode("utf-16")
    profiles[0].parent.mkdir()
    profiles[0].write_bytes(original)
    allowed = (tmp_path, "RemoteSigned", "Unrestricted")
    first, second = _install_mouse_prompt(tmp_path, [allowed, allowed])
    once = [path.read_bytes() for path in profiles]
    assert once[0].startswith(original)
    assert all(data for data in once)
    assert first["profiles"] == second["profiles"] == dict(zip(_MOUSE_PROMPT_EDITIONS, once, strict=True))
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", ". $env:TEST_PROFILE; prompt"],
        env={**os.environ, "USERPROFILE": str(tmp_path), "WT_SESSION": "test", "TEST_PROFILE": str(profiles[0])},
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == b"original"
    assert not result.stderr
    for protected_content in (b"# SIG # Begin signature block", b"function prompt {}\x00"):
        profiles[0].write_bytes(protected_content)
        profiles[1].unlink()
        (outcome,) = _install_mouse_prompt(tmp_path, [allowed])
        assert not outcome["failed"], outcome
        assert "追記できません" in outcome["output"]
        assert str(profiles[0]) in outcome["output"]
        assert profiles[0].read_bytes() == protected_content
        assert profiles[1].read_bytes() == once[1]


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell実行体が見つからない")
def test_mouse_prompt_removes_loader_where_execution_policy_blocks_profiles(tmp_path: Path) -> None:
    user = "Set-Alias ll Get-ChildItem # 既存の設定"
    originals = {
        "utf16": b"\xff\xfe" + user.encode("utf-16-le"),
        "utf8-bom": user.encode("utf-8-sig"),
        "utf8": user.encode("utf-8"),
        "cp932": user.encode("cp932"),
    }
    loader = (
        'if (Test-Path -LiteralPath "$env:USERPROFILE\\AppData\\Roaming\\dotfiles\\mouse_prompt.ps1") '
        '{ . "$env:USERPROFILE\\AppData\\Roaming\\dotfiles\\mouse_prompt.ps1" }'
    )
    signed = b"# SIG # Begin signature block\r\n"
    protected = {"signed-appended": signed + f"\r\n{loader}\r\n".encode("ascii"), "signed": signed}
    for name, data in {**originals, **protected}.items():
        (tmp_path / name / "WindowsPowerShell").mkdir(parents=True)
        (tmp_path / name / "WindowsPowerShell/Microsoft.PowerShell_profile.ps1").write_bytes(data)
    created, absent = tmp_path / "created", tmp_path / "absent"
    appendable = [created, *(tmp_path / name for name in originals)]
    blockable = [*appendable, absent, *(tmp_path / name for name in protected)]
    steps = [
        *((documents, "RemoteSigned", "Unrestricted") for documents in appendable),
        (created, "fail", "fail"),
        *((documents, "Restricted", "AllSigned") for documents in blockable),
        *((documents, "AllSigned", "Restricted") for documents in blockable),
    ]
    outcomes = _install_mouse_prompt(tmp_path, steps)
    assert not any(outcome["failed"] for outcome in outcomes), outcomes
    allowed, (unknown,), blocked, again = (
        outcomes[: len(appendable)],
        outcomes[len(appendable) : len(appendable) + 1],
        outcomes[len(appendable) + 1 : len(appendable) + 1 + len(blockable)],
        outcomes[len(appendable) + 1 + len(blockable) :],
    )
    for outcome in allowed:
        assert all(
            b"mouse_prompt" in data or "mouse_prompt".encode("utf-16-le") in data for data in outcome["profiles"].values()
        )
    for name, outcome in zip(originals, allowed[1:], strict=True):
        assert outcome["profiles"]["WindowsPowerShell"].startswith(originals[name])
    assert unknown["profiles"] == allowed[0]["profiles"]
    assert unknown["output"].count("実行ポリシーを判別できない") == 2
    assert [outcome["profiles"] for outcome in again] == [outcome["profiles"] for outcome in blocked]
    expected = [None, *originals.values(), None, *protected.values()]
    assert [outcome["profiles"]["WindowsPowerShell"] for outcome in blocked] == expected
    assert all(outcome["profiles"]["PowerShell"] is None for outcome in blocked)
    assert "外せません" in blocked[-2]["output"]
    assert not any(outcome["output"].strip() for outcome in blocked[:-2] + blocked[-1:])


@pytest.mark.skipif(sys.platform != "linux" or POWERSHELL is None, reason="Linuxの疑似端末とpwshが必要")
def test_mouse_prompt_composes_once_with_existing_status(tmp_path: Path) -> None:
    assert POWERSHELL is not None
    helper = REPO_ROOT / ".chezmoi-source/AppData/Roaming/dotfiles/mouse_prompt.ps1"
    script = tmp_path / "test.ps1"
    script.write_text(
        'function prompt { "status=$? code=$LASTEXITCODE" }\n'
        ". $env:TEST_HELPER\n. $env:TEST_HELPER\n/bin/false\nprompt\n[Environment]::Exit(0)\n",
        encoding="utf-8",
    )
    for session, count in (("fixture", 1), ("", 0)):
        master, slave = os.openpty()
        with os.fdopen(master, "r+b", buffering=0), os.fdopen(slave, "r+b", buffering=0) as tty:
            subprocess.run(
                [POWERSHELL, "-NoProfile", "-NoLogo", "-NoExit", "-File", str(script)],
                env={**os.environ, "HOME": str(tmp_path), "WT_SESSION": session, "TEST_HELPER": str(helper)},
                stdin=tty,
                stdout=tty,
                stderr=subprocess.PIPE,
                check=True,
                timeout=15,
            )
            tty.close()
            output = read_pty_output(master)
            assert b"status=False code=1" in output
            assert output.count(b"\033[?1003l") == output.count(b"\033[?1006l") == count
            assert b"\033[?1004l" not in output

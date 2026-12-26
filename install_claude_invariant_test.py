import os
import pathlib
import shutil
import subprocess
import typing

import pytest

from _test_helpers import REPO_ROOT, installer_runners, make_command_stubs, read_log_lines, run_installer, serve_repository


@pytest.fixture(name="raw_base_url", scope="module")
def local_raw_base_url() -> typing.Iterator[str]:
    yield from serve_repository()


@pytest.mark.parametrize("kind", installer_runners())
def test_configures_both_agents_with_basics_only(kind: str, tmp_path: pathlib.Path, raw_base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin, stub_log = make_command_stubs(tmp_path)

    result = run_installer(kind, home, raw_base_url, stub_bin=stub_bin, stub_log=stub_log)

    joined = "\n".join(read_log_lines(stub_log))
    expected = [
        "claude plugin marketplace add ak110/dotfiles --scope=user",
        "claude plugin marketplace update ak110-dotfiles",
        "claude plugin install agent-basics@ak110-dotfiles --scope=user",
        "claude plugin update agent-basics@ak110-dotfiles --scope=user",
        "codex plugin marketplace add ak110/dotfiles"
        " --sparse .claude-plugin --sparse agent-toolkit --sparse agent-basics --json",
        "codex plugin marketplace upgrade ak110-dotfiles --json",
        "codex plugin add agent-basics@ak110-dotfiles --json",
    ]
    last_index = -1
    for command in expected:
        index = joined.find(command, last_index + 1)
        assert index > last_index, f"未呼び出しまたは順序違反: {command!r}\nlog={joined}"
        last_index = index
    assert "agent-toolkit@" not in joined
    assert "codex app-server" not in joined
    assert "Claude Code・Codexのagent-basics設定が完了しました。" in result.stdout
    assert result.stderr == ""
    assert not (home / ".local/bin").exists()


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1の標準エラー処理を検証する")
@pytest.mark.parametrize("exit_code", [0, 23])
def test_daemon_restart_recipe_preserves_native_exit(tmp_path: pathlib.Path, exit_code: int) -> None:
    powershell = shutil.which("powershell.exe")
    assert powershell is not None
    (tmp_path / "codex.cmd").write_text(
        f'@echo off\n>&2 echo {{"status":"shutdown_requested"}}\necho {{"status":"restarted"}}\nexit /b {exit_code}\n',
        encoding="ascii",
    )
    guide = (REPO_ROOT / "docs/development/operations-codex.md").read_text(encoding="utf-8")
    recipe = guide.split("```powershell\n", 1)[1].split("```", 1)[0]
    strict = "Set-StrictMode -Version Latest\n$ErrorActionPreference = 'Stop'\n$env:PATH = \"$PSScriptRoot;$env:PATH\"\n"
    shell = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    old_runner = tmp_path / "old-restart.ps1"
    old_runner.write_text(
        strict + "codex app-server daemon restart 2>&1 | ForEach-Object { \"$_\" }\n'REACHED'\n",
        encoding="utf-8-sig",
    )
    old = subprocess.run(
        [*shell, str(old_runner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert old.returncode != 0
    assert "NativeCommandError" in old.stderr
    assert "REACHED" not in old.stdout
    runner = tmp_path / "restart.ps1"
    runner.write_text(
        strict + recipe + "if ($ErrorActionPreference -ne 'Stop') { exit 99 }\nexit $restartExit\n",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [*shell, str(runner)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    assert '{"status":"shutdown_requested"}' in result.stdout
    assert '{"status":"restarted"}' in result.stdout


_NATIVE_STDERR_HARNESS = r"""
param([string] $Root, [string] $Work)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$env:PATH = "$Work;$env:PATH"
function Get-FunctionText([string] $Path, [string] $Name) {
    $tokens = $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref] $tokens, [ref] $errors)
    $definition = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $Name
    }, $true)
    if ($null -eq $definition) { throw "$Name が $Path にありません" }
    return $definition.Extent.Text
}
function Write-Stub([string] $Name, [string[]] $Lines) {
    Set-Content -LiteralPath (Join-Path $Work "$Name.cmd") -Value (@('@echo off') + $Lines) -Encoding ascii
}
function Write-Text([string] $Path, [string] $Value) {
    $full = Join-Path $Work $Path
    $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $full)
    Set-Content -LiteralPath $full -Encoding ascii -Value $Value
}
$installer = Join-Path $Root 'install-claude.ps1'
$functions = @(
    @($installer, 'Invoke-RequiredClaudeCommand'),
    @($installer, 'Install-AgentBasicsPlugin'),
    @($installer, 'Get-CodexPluginState'),
    @($installer, 'Get-CodexExpectedPluginVersion'),
    @($installer, 'Initialize-CodexMarketplace'),
    @((Join-Path $Root 'libexec/optimize-power-settings.ps1'), 'Get-UsbSelectiveSuspendIndex'),
    @((Join-Path $Root 'libexec/desktop_commander_mcp.ps1'), 'Assert-DesktopCommanderMcpMigration')
)
foreach ($function in $functions) {
    . ([scriptblock]::Create((Get-FunctionText $function[0] $function[1])))
}
$templatePath = Join-Path $Root '.chezmoi-source/run_after_post-apply-windows.ps1.tmpl'
$template = Get-Content -LiteralPath $templatePath -Raw -Encoding UTF8
$start = $template.IndexOf('$uvToolBaseDir = $null')
$end = $template.IndexOf('if (-not $uvToolBaseDir)')
$uvSnippet = [scriptblock]::Create($template.Substring($start, $end - $start))
$basicsPluginId = 'agent-basics@ak110-dotfiles'

Write-Stub 'claude' @(
    '>&2 echo claude-progress',
    '>>"%~dp0claude.log" echo %*',
    'if "%2"=="update" exit /b 0',
    'if "%3"=="update" exit /b 0',
    'exit /b 1'
)
Write-Stub 'codex' @(
    '>&2 echo codex-progress',
    'if "%2"=="list" type "%~dp0plugin-list.json"',
    'if "%3"=="list" type "%~dp0marketplace-list.json"',
    'exit /b %STUB_EXIT%'
)
Write-Stub 'powercfg' @('>&2 echo powercfg-progress', 'echo Current AC Power Setting Index: 0x00000001', 'exit /b %STUB_EXIT%')
Write-Stub 'uv' @('>&2 echo uv-progress', 'echo C:\uv-tools-from-stub', 'exit /b %STUB_EXIT%')
Write-Text 'plugin-list.json' '{"installed":[{"pluginId":"agent-basics@ak110-dotfiles","version":"1.2.3","enabled":true}]}'
Write-Text 'marketplace/.claude-plugin/marketplace.json' '{"plugins":[{"name":"agent-basics","source":"./agent-basics"}]}'
Write-Text 'marketplace/agent-basics/.codex-plugin/plugin.json' '{"name":"agent-basics","version":"9.9.9"}'
$marketplaces = @{ marketplaces = @(@{ name = 'ak110-dotfiles'; root = (Join-Path $Work 'marketplace') }) }
Write-Text 'marketplace-list.json' (ConvertTo-Json -Compress -Depth 5 $marketplaces)
$failed = 0
function Test-Case([string] $Name, [string] $ExitCode, [scriptblock] $Check) {
    $env:STUB_EXIT = $ExitCode
    try {
        $detail = & $Check
        if ($detail) { throw $detail }
        Write-Output "PASS $Name"
    } catch {
        Write-Output "FAIL $Name $($_.Exception.Message -replace '\s+', ' ')"
        $script:failed++
    }
}
Test-Case 'claude-continues' '0' {
    Install-AgentBasicsPlugin | Out-Null
    $log = @(Get-Content -LiteralPath (Join-Path $Work 'claude.log'))
    if ($log.Count -ne 4) { "呼び出しが4回でない: $($log -join ' / ')" }
}
Test-Case 'codex-list-success' '0' {
    $state = Get-CodexPluginState
    if ($null -eq $state -or -not $state.Present -or $state.Version -ne '1.2.3') { "想定外の状態: $state" }
}
Test-Case 'codex-list-failure' '5' {
    if ($null -ne (Get-CodexPluginState)) { '0以外の終了で$nullにならない' }
}
Test-Case 'codex-marketplace-success' '0' {
    $version = Get-CodexExpectedPluginVersion
    if ($version -ne '9.9.9') { "想定外のversion: $version" }
}
Test-Case 'codex-marketplace-failure' '5' {
    try { Get-CodexExpectedPluginVersion | Out-Null; '例外にならない' } catch {
        $message = $_.Exception.Message
        if ($message -ne 'Codexマーケットプレイス一覧を取得できません。') { "想定外の例外: $message" }
    }
}
function Invoke-CodexMarketplaceUpgrade { $script:preference = $ErrorActionPreference }
function Invoke-CodexMarketplaceScopeMigration { throw "移行の失敗: $ErrorActionPreference" }
Test-Case 'codex-marketplace-add-success' '0' {
    $script:codexMarketplaceReady = $false
    Initialize-CodexMarketplace
    if ($script:preference -ne 'Stop') { "更新の処理へエラー設定が漏れた: $script:preference" }
}
Test-Case 'codex-marketplace-add-failure' '5' {
    $script:codexMarketplaceReady = $false
    try { Initialize-CodexMarketplace; '例外にならない' } catch {
        $message = $_.Exception.Message
        if ($message -notmatch 'codex-progress' -or $message -notmatch '移行の失敗: Stop') { "想定外の例外: $message" }
    }
}
Test-Case 'powercfg-success' '0' {
    $index = @(Get-UsbSelectiveSuspendIndex)
    if ($index -notcontains 1) { "想定外の値: $index" }
}
Test-Case 'powercfg-failure' '2' {
    try { Get-UsbSelectiveSuspendIndex | Out-Null; '例外にならない' } catch {
        $message = $_.Exception.Message
        if ($message -notmatch '^powercfg /query が失敗しました \(exit=2\)。次の操作:') { "想定外の例外: $message" }
    }
}
Write-Stub 'python' @('>&2 echo python-progress', 'exit /b %STUB_EXIT%')
foreach ($name in 'store.json', 'master_bearer', 'cookie_secret') { Write-Text "services\mcp-auth-proxy\$name" 'stored' }
$env:USERPROFILE = $Work
$env:MCP_PROXY_CONF = Join-Path $Work 'services\mcp-auth-proxy'
function Get-DesktopCommanderMcpPython { Join-Path $Work 'python.cmd' }
Test-Case 'mcp-migration-success' '0' { Assert-DesktopCommanderMcpMigration $null }
Test-Case 'mcp-migration-failure' '1' {
    try { Assert-DesktopCommanderMcpMigration $null; '例外にならない' } catch {
        $message = $_.Exception.Message
        if ($message -notmatch 'store\.json を読み取れません') { "想定外の例外: $message" }
    }
}
Test-Case 'uv-success' '0' {
    . $uvSnippet
    if ($uvToolBaseDir -ne 'C:\uv-tools-from-stub') { "想定外のパス: $uvToolBaseDir" }
}
Test-Case 'uv-failure' '3' {
    . $uvSnippet
    if ($null -ne $uvToolBaseDir) { "0以外の終了で既定へ戻らない: $uvToolBaseDir" }
}
exit $failed
"""


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1の標準エラー処理を検証する")
def test_native_stderr_does_not_stop_strict_callers(tmp_path: pathlib.Path) -> None:
    powershell = shutil.which("powershell.exe")
    assert powershell is not None
    harness = tmp_path / "harness.ps1"
    harness.write_text(_NATIVE_STDERR_HARNESS, encoding="utf-8-sig")
    work = tmp_path / "work"
    work.mkdir()
    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
            "-Root",
            str(REPO_ROOT),
            "-Work",
            str(work),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "FAIL" not in result.stdout

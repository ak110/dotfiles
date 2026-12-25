# 目印の場所は`libexec/update_stopped_services.py`、`libexec/atk_serve_service.ps1`、`libexec/desktop_commander_mcp.ps1`、
# `pytools/_internal/setup_media_remote.py`、`bin/update-dotfiles.cmd`と共有する。 pyfltr: allow-comment(連動先)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'atk_serve_service.ps1')

function Get-UpdateStoppedDirectory { Join-Path $env:LOCALAPPDATA 'dotfiles\update-stopped' }

function Set-UpdateStoppedMarker {
    [CmdletBinding(SupportsShouldProcess)]
    param([string]$Name)

    if (-not $PSCmdlet.ShouldProcess($Name, '停止の目印を記録')) {
        throw "目印を記録しなかったため、停止を中止します: $Name"
    }
    $directory = Get-UpdateStoppedDirectory
    [void](New-Item -ItemType Directory -Force -Path $directory)
    Set-Content -LiteralPath (Join-Path $directory $Name) -Value '' -Encoding UTF8
}

function Get-UpdateStoppedName {
    $directory = Get-UpdateStoppedDirectory
    if (-not (Test-Path -LiteralPath $directory -PathType Container)) { return @() }
    return @(Get-ChildItem -LiteralPath $directory -File | ForEach-Object { $_.Name } | Sort-Object)
}

function Invoke-UpdateStoppedMediaRemoteStart {
    $uv = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    $toolDir = $null
    if (Test-Path -LiteralPath $uv) {
        # Windows PowerShell 5.1ではStopのまま標準エラーをリダイレクトすると最初の1行で止まるため、呼び出しの範囲だけContinueにする。
        # pyfltr: allow-comment(外部制約)
        $output = @(& { $ErrorActionPreference = 'Continue'; & $uv tool dir 2>$null })
        if ($LASTEXITCODE -eq 0 -and $output.Count) { $toolDir = "$($output[0])".Trim() }
    }
    if (-not $toolDir) { $toolDir = Join-Path $env:APPDATA 'uv\tools' }
    $python = Join-Path $toolDir 'pytools\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "pytoolsのPythonが見つかりません: $python" }
    $code = 'from pytools._internal.setup_media_remote import resume_stopped; print(int(resume_stopped()))'
    $output = @(& { $ErrorActionPreference = 'Continue'; & $python -c $code 2>&1 })
    if ($LASTEXITCODE -ne 0) { throw (($output | ForEach-Object { "$_" }) -join ' ').Trim() }
    return $output.Count -gt 0 -and $output[-1] -eq '1'
}

# 管理Pythonの更新より先に判定するため、Pythonに依存せずchezmoiの役割定義を読む。 pyfltr: allow-comment(判断の理由)
function Test-DesktopCommanderMcpRole {
    $source = Join-Path (Split-Path -Parent $PSScriptRoot) '.chezmoi-source'
    $answer = & chezmoi --source $source execute-template '{{ has (lower .chezmoi.hostname) .host_roles.desktop_commander_mcp }}'
    if ($LASTEXITCODE -ne 0 -or $answer -notin 'true', 'false') {
        throw "chezmoiでdesktop_commander_mcpの役割を確認できません（exit=$LASTEXITCODE）。"
    }
    return $answer -eq 'true'
}

function Invoke-UpdateMcpMigrationCleanup {
    $legacy = Join-Path $env:USERPROFILE 'services\mcp-auth-proxy'
    if (-not (Test-Path -LiteralPath $legacy -PathType Container)) { return }
    foreach ($scriptName in 'run_bridge.pyw', 'run_proxy.pyw', 'server.py') {
        if (-not (Test-Path -LiteralPath (Join-Path $legacy $scriptName) -PathType Leaf)) { return }
    }
    if (-not (Test-DesktopCommanderMcpReady)) { return }
    foreach ($directory in $legacy, (Split-Path -Parent $legacy)) {
        if ((Get-Item -LiteralPath $directory -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
    }
    if ($env:MCP_PROXY_CONF) {
        $conf = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($env:MCP_PROXY_CONF)
        if ($conf -eq $legacy -or $conf.StartsWith("$legacy\", [StringComparison]::OrdinalIgnoreCase)) { return }
    }
    [IO.Directory]::Delete($legacy, $true)
}

function Invoke-UpdateStoppedResume {
    $result = [pscustomobject]@{ Resumed = @(); Failures = @() }
    $mcpChecked = $false
    foreach ($name in @(Get-UpdateStoppedName)) {
        try {
            switch ($name) {
                { $_ -in 'desktop-commander-mcp', 'DesktopCommanderBridge', 'McpAuthProxy' } {
                    if ($mcpChecked) { continue }
                    $mcpChecked = $true
                    if (-not (Test-DesktopCommanderMcpRole)) { continue }
                    . (Join-Path $PSScriptRoot 'desktop_commander_mcp.ps1')
                    $failures = [System.Collections.Generic.List[string]]::new()
                    $result.Resumed += @(Invoke-DesktopCommanderMcpStart -Errors $failures)
                    $result.Failures += $failures.ToArray()
                    if (-not $failures.Count) {
                        try {
                            Invoke-UpdateMcpMigrationCleanup
                        } catch {
                            [Console]::Error.WriteLine("旧配置を削除できません: $_。登録と待ち受けを確認し、update-dotfilesを再実行してください。")
                        }
                    }
                }
                'atk-serve' {
                    if (Invoke-AtkServeServiceStart) { $result.Resumed += 'atk serve' }
                }
                'media-remote' {
                    if (Invoke-UpdateStoppedMediaRemoteStart) { $result.Resumed += 'メディアリモコン' }
                }
                default { }
            }
        } catch {
            $result.Failures += "${name}: $_"
        }
    }
    return $result
}

function Write-UpdateStoppedResumeResult($Result) {
    if ($Result.Resumed.Count) {
        [Console]::Error.WriteLine("更新の間に止めた$($Result.Resumed -join '・')を再開しました。")
    }
    foreach ($failure in $Result.Failures) {
        [Console]::Error.WriteLine("更新の間に止めた常駐を再開できません（$failure）。update-dotfilesを再実行してください。")
    }
}

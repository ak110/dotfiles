# update-dotfilesが更新の間に止めた常駐を、止めた側によらず1か所で再開する。止めたことは常駐ごとの目印のファイルで渡す。  pyfltr: allow-comment
# 止める側は止める前に目印を書く。再開は、目印を読み、止めたものを全部起動し直して目印を消す。  pyfltr: allow-comment
# 再開はupdate-dotfilesの各層（cmd、bootstrap、更新本体、jobのworker）の終了時に呼ばれ、先に再開した層が目印を消すため二重に起動しない。post-applyの工程は再開しない。  pyfltr: allow-comment
# 目印の場所は`libexec/update_stopped_services.py`、`libexec/desktop_commander_mcp.ps1`、`pytools/_internal/setup_media_remote.py`、`bin/update-dotfiles.cmd`と共有する。  pyfltr: allow-comment
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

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
    # 起動の手順（対話セッションでの起動と確認）はpost-applyの工程と同じPython実装へ委ねる。成功すると目印を消す。  pyfltr: allow-comment
    $uv = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    $toolDir = $null
    if (Test-Path -LiteralPath $uv) {
        # Windows PowerShell 5.1ではStopのまま標準エラーをリダイレクトすると最初の1行で止まるため、呼び出しの範囲だけContinueにする。  pyfltr: allow-comment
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

# 管理Pythonの更新より先に判定するため、Pythonに依存せずchezmoiの役割定義を読む。  pyfltr: allow-comment
function Test-DesktopCommanderMcpRole {
    $source = Join-Path (Split-Path -Parent $PSScriptRoot) '.chezmoi-source'
    $answer = & chezmoi --source $source execute-template '{{ has (lower .chezmoi.hostname) .host_roles.desktop_commander_mcp }}'
    if ($LASTEXITCODE -ne 0 -or $answer -notin 'true', 'false') {
        throw "chezmoiでdesktop_commander_mcpの役割を確認できません（exit=$LASTEXITCODE）。"
    }
    return $answer -eq 'true'
}

function Invoke-UpdateMcpStop {
    $failures = [System.Collections.Generic.List[string]]::new()
    $stage = '役割の確認'
    try {
        if (-not (Test-DesktopCommanderMcpRole)) { return }
        . (Join-Path $PSScriptRoot 'desktop_commander_mcp.ps1')
        $stage = '停止'
        $stoppedTasks = @(Invoke-DesktopCommanderMcpStop -Errors $failures)
        if ($stoppedTasks.Count) { Write-UpdateError ("更新の間、$($stoppedTasks -join '・')を止めます。更新の後に再開します。") }
    } catch {
        $failures.Add("DesktopCommanderBridge・McpAuthProxy: $stage $_（$($_.InvocationInfo.ScriptLineNumber)行目）")
    }
    foreach ($failure in $failures) {
        Write-UpdateError ("常駐を止められないまま更新を続けます: $failure。chezmoiの役割設定とタスク スケジューラの該当タスクを確認し、原因を解消してからupdate-dotfilesを再実行してください。")
    }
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
                'media-remote' {
                    if (Invoke-UpdateStoppedMediaRemoteStart) { $result.Resumed += 'メディアリモコン' }
                }
                # 知らない名前は新しい版が書いたものなので、その版の再開に任せて残す。  pyfltr: allow-comment
                default { }
            }
        } catch {
            $result.Failures += "${name}: $_"
        }
    }
    return $result
}

# 再開の結果をユーザーへ伝える。失敗しても更新の終了コードは変えない。  pyfltr: allow-comment
function Write-UpdateStoppedResumeResult($Result) {
    if ($Result.Resumed.Count) {
        [Console]::Error.WriteLine("更新の間に止めた$($Result.Resumed -join '・')を再開しました。")
    }
    foreach ($failure in $Result.Failures) {
        [Console]::Error.WriteLine("更新の間に止めた常駐を再開できません（$failure）。update-dotfilesを再実行してください。")
    }
}

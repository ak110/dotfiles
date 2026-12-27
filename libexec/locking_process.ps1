if (-not (Test-Path Variable:mediaRemoteBin)) {
    $mediaRemoteBin = Join-Path $env:USERPROFILE '.local\bin\dotfiles-media-remote.exe'
}
$mediaRemoteServePattern = '(?:\s+"?serve"?(?:\s|$)|\s*$)'
$mediaRemotePythonPattern = '^\s*(?:"(?:[^"]*[\\/])?python[^"\\/]*"|(?:[^\s"]*[\\/])?python[^\s"\\/]*)\s+' +
    '(?:-m\s+"?pytools\.media_remote"?|"?' + [regex]::Escape($mediaRemoteBin) + '"?)' + $mediaRemoteServePattern
function Test-MediaRemoteProcess {
    param([object] $Process)
    $isBin = $Process.ExecutablePath -and
        $Process.ExecutablePath.Equals($mediaRemoteBin, [System.StringComparison]::OrdinalIgnoreCase)
    if (-not $Process.CommandLine) { return [bool]$isBin }
    $pattern = if ($isBin) { '^\s*(?:"[^"]*"|[^\s"]+)' + $mediaRemoteServePattern } else { $mediaRemotePythonPattern }
    $opts = [System.Text.RegularExpressions.RegexOptions]::IgnoreCase -bor [System.Text.RegularExpressions.RegexOptions]::CultureInvariant
    return [regex]::IsMatch($Process.CommandLine, $pattern, $opts)
}
function Get-PytoolsEnvLockingProcess {
    param([string]$Directory = $uvToolDir, [int[]]$ExcludeIds = @())
    $prefix = $Directory.TrimEnd('\') + '\'
    foreach ($process in Get-CimInstance Win32_Process -OperationTimeoutSec 30 -ErrorAction Stop) {
        if ($process.ProcessId -in $ExcludeIds) { continue }
        $isMediaRemote = Test-MediaRemoteProcess $process
        $isInToolEnv = $process.ExecutablePath -and
            $process.ExecutablePath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
        if ($isInToolEnv -or $isMediaRemote) {
            $process | Select-Object *, @{Name = 'IsMediaRemote'; Expression = { $isMediaRemote } }
        }
    }
}

function Get-LockingProcessKind {
    param([object] $Process)
    $cmd = if ($Process.PSObject.Properties['CommandLine'] -and $Process.CommandLine) { [string]$Process.CommandLine } else { '' }
    $opts = [System.Text.RegularExpressions.RegexOptions]::IgnoreCase -bor [System.Text.RegularExpressions.RegexOptions]::CultureInvariant
    if ($cmd.IndexOf('pytools.desktop_commander_mcp', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        if ($cmd.IndexOf('pytools.desktop_commander_mcp.server', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
            [regex]::IsMatch($cmd, '(?:^|\s)proxy(?:\s|$)', $opts)) {
            return 'McpAuthProxy'
        }
        if ([regex]::IsMatch($cmd, '(?:^|\s)bridge(?:\s|$)', $opts)) {
            return 'DesktopCommanderBridge'
        }
        return 'DesktopCommander'
    }
    if ([regex]::IsMatch($cmd, 'agent_toolkit[/\\]_agents_server[/\\]service\.py|agents_server_mcp\.py', $opts)) {
        return 'agents_server'
    }
    if ($cmd.IndexOf('agent-toolkit', [StringComparison]::OrdinalIgnoreCase) -ge 0 -and
        $cmd.IndexOf('launch.py', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        return 'agent-toolkitのlaunch.py'
    }
    if ($cmd.IndexOf('remote-helper-uv', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
        $cmd.IndexOf('atk_serve_plans_remote_helper.py', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
        $cmd.IndexOf('atk_serve_sessions_remote_helper.py', [StringComparison]::OrdinalIgnoreCase) -ge 0) {
        return 'atkの遠隔補助'
    }
    return 'その他'
}

function Format-LockingProcessDetail {
    param([object[]]$Processes)
    ($Processes | ForEach-Object { "$(Get-LockingProcessKind $_) ($($_.Name), PID=$($_.ProcessId))" }) -join ', '
}

function Invoke-PytoolsMediaRemoteStop {
    param([object[]]$Processes)
    foreach ($listed in $Processes) {
        if (-not $listed.IsMediaRemote) { throw '再起動できないプロセスは停止しません。' }
        $current = Get-Process -Id $listed.ProcessId -ErrorAction SilentlyContinue
        if (-not $current) { continue }
        try {
            [void]$current.Handle
            if ($current.HasExited) { continue }
            $started = $current.StartTime.ToUniversalTime()
            $started = $started.AddTicks(-($started.Ticks % 10))
            if ($started -ne $listed.CreationDate.ToUniversalTime()) {
                throw "PID=$($listed.ProcessId)の所有者が変わったため更新を見送ります。"
            }
            $current.Kill()
            if (-not $current.WaitForExit(5000)) { throw "PID=$($listed.ProcessId)が停止しません。" }
        } catch {
            if (-not $current.HasExited) { throw }
        } finally { $current.Dispose() }
    }
}

# DesktopCommanderBridge・McpAuthProxyの停止と再開を、bootstrap、post-apply、`update_stopped.ps1`の共通の再開で共用する。  pyfltr: allow-comment
# 止めたことは`update_stopped.ps1`と同じ目印のファイルで渡す。停止の対象はタスクとその起動したプロセスの木に限る。  pyfltr: allow-comment
$DesktopCommanderMcpTaskNames = @('DesktopCommanderBridge', 'McpAuthProxy')
function Get-DesktopCommanderMcpMarker { Join-Path $env:LOCALAPPDATA 'dotfiles\update-stopped\desktop-commander-mcp' }

function Get-DesktopCommanderMcpTaskFolder {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { return $null }
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    return $service.GetFolder('\')
}

function Get-DesktopCommanderMcpProcessTree {
    param([object[]]$Processes, [int[]]$RootIds)
    $found = @{}
    $queue = [System.Collections.Generic.Queue[object]]::new()
    foreach ($process in $Processes) {
        if ($process.ProcessId -in $RootIds) { $found[$process.ProcessId] = $process; $queue.Enqueue($process) }
    }
    while ($queue.Count) {
        $parent = $queue.Dequeue()
        foreach ($process in $Processes) {
            # 親が終わった後に同じPIDを再利用した別のプロセスの子を含めないよう、親より後に生まれたものだけをたどる。  pyfltr: allow-comment
            if ($process.ParentProcessId -eq $parent.ProcessId -and -not $found.ContainsKey($process.ProcessId) -and
                $process.CreationDate -ge $parent.CreationDate) {
                $found[$process.ProcessId] = $process
                $queue.Enqueue($process)
            }
        }
    }
    return @($found.Values)
}

function Invoke-DesktopCommanderMcpProcessStop {
    param([object[]]$Processes)
    $alive = @()
    foreach ($listed in $Processes) {
        $current = Get-Process -Id $listed.ProcessId -ErrorAction SilentlyContinue
        if (-not $current) { continue }
        # CIMの生成日時はマイクロ秒精度なので、100nsの末尾桁をそろえてPIDの再利用を見分ける。  pyfltr: allow-comment
        $started = $current.StartTime.ToUniversalTime()
        $started = $started.AddTicks(-($started.Ticks % 10))
        if ($started -ne $listed.CreationDate.ToUniversalTime()) { continue }
        Stop-Process -Id $listed.ProcessId -Force -ErrorAction SilentlyContinue
        $alive += $listed.ProcessId
    }
    foreach ($id in $alive) {
        $current = Get-Process -Id $id -ErrorAction SilentlyContinue
        if ($current -and -not $current.WaitForExit(10000)) { throw "PID=${id}が停止しません。" }
    }
}

# 目印は停止の前に書き、途中で失敗しても再開されるようにする。  pyfltr: allow-comment
function Invoke-DesktopCommanderMcpStop {
    $folder = Get-DesktopCommanderMcpTaskFolder
    if (-not $folder) { return @() }
    $stopped = @()
    $processes = $null
    foreach ($name in $DesktopCommanderMcpTaskNames) {
        try { $task = $folder.GetTask($name) } catch { continue }
        $roots = @($task.GetInstances(0) | ForEach-Object { [int]$_.EnginePID } | Where-Object { $_ })
        if (-not $roots.Count) { continue }
        if ($null -eq $processes) { $processes = @(Get-CimInstance Win32_Process -OperationTimeoutSec 30 -ErrorAction Stop) }
        $marker = Get-DesktopCommanderMcpMarker
        [void](New-Item -ItemType Directory -Force -Path (Split-Path -Parent $marker))
        Set-Content -LiteralPath $marker -Value '' -Encoding UTF8
        $tree = Get-DesktopCommanderMcpProcessTree -Processes $processes -RootIds $roots
        # タスクの停止はタスクの起動したプロセスだけを終わらせ、子孫を残すため、先に一覧を取っておいて残りを止める。  pyfltr: allow-comment
        $task.Stop(0)
        Invoke-DesktopCommanderMcpProcessStop -Processes $tree
        $stopped += $name
    }
    return $stopped
}

function Invoke-DesktopCommanderMcpStart {
    $folder = Get-DesktopCommanderMcpTaskFolder
    if (-not $folder) { return @() }
    $marker = Get-DesktopCommanderMcpMarker
    if (-not (Test-Path -LiteralPath $marker)) { return @() }
    $started = @()
    foreach ($name in $DesktopCommanderMcpTaskNames) {
        try { $task = $folder.GetTask($name) } catch { continue }
        if (-not $task.Enabled) { continue }  # 緊急時に無効にしたタスクは起動しない。  pyfltr: allow-comment
        [void]$task.Run($null)
        $started += $name
    }
    Remove-Item -LiteralPath $marker -Force
    return $started
}

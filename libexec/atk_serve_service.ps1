# 管理Pythonを入れ替える間だけ、常駐する`atk serve`を止める。Pythonがない間も動くよう、Pythonに依存しない。
# 停止の目印と稼働中の記録の場所と中身は`agent-toolkit/agent_toolkit/_atk/serve_service_state.py`、
# タスク名は同じ場所の`serve_service.py`と共有する。 pyfltr: allow-comment(連動先)
Set-StrictMode -Version Latest

function Get-AtkServeStatePath([string]$Name) { Join-Path $env:LOCALAPPDATA "agent-toolkit\serve\$Name" }

function Get-AtkServeServiceProcess {
    param([object[]]$Processes)
    $record = Get-AtkServeStatePath 'service.json'
    if (-not (Test-Path -LiteralPath $record -PathType Leaf)) { return @() }
    try { $running = Get-Content -LiteralPath $record -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return @() }
    $launcher = @($Processes | Where-Object {
        $_.ProcessId -eq $running.pid -and $_.CommandLine -and
        $_.CommandLine.IndexOf('serve_windows_service.py', [StringComparison]::OrdinalIgnoreCase) -ge 0
    })
    if (-not $launcher.Count) { return @() }
    $found = [System.Collections.Generic.List[object]]::new()
    $pending = [System.Collections.Generic.Queue[object]]::new()
    $pending.Enqueue($launcher[0])
    while ($pending.Count) {
        $parent = $pending.Dequeue()
        $found.Add($parent)
        foreach ($child in $Processes) {
            if ($child.ParentProcessId -ne $parent.ProcessId -or $child.CreationDate -lt $parent.CreationDate) { continue }
            # 週次の作業は`atk serve`を止めても続くため、止める対象に数えない。 pyfltr: allow-comment(判断の理由)
            if ($child.CommandLine -match 'atk\.py"?\s+weekly\s+run') { continue }
            $pending.Enqueue($child)
        }
    }
    return $found.ToArray()
}

function Invoke-AtkServeServiceStop {
    param([object[]]$Processes)
    # 途中で終わっても`Invoke-UpdateStoppedResume`が再開できるよう、先に更新側の目印を置く。 pyfltr: allow-comment(判断の理由)
    Set-UpdateStoppedMarker 'atk-serve'
    [IO.File]::WriteAllText((Get-AtkServeStatePath 'service-stopped'), 'update')
    $deadline = [DateTime]::UtcNow.AddSeconds(25)
    foreach ($listed in $Processes) {
        while ($true) {
            $current = Get-CimInstance Win32_Process -Filter "ProcessId=$($listed.ProcessId)" -OperationTimeoutSec 30
            if (-not $current -or $current.CreationDate -ne $listed.CreationDate) { break }
            if ([DateTime]::UtcNow -ge $deadline) { throw "atk serve（PID=$($listed.ProcessId)）が停止しません。" }
            Start-Sleep -Milliseconds 200
        }
    }
}

function Invoke-AtkServeServiceStart {
    $stopped = Get-AtkServeStatePath 'service-stopped'
    $started = $false
    # `atk serve stop`で止めたものと、その後に起動し直したものには触れない。 pyfltr: allow-comment(判断の理由)
    if ((Test-Path -LiteralPath $stopped -PathType Leaf) -and [IO.File]::ReadAllText($stopped).Trim() -eq 'update') {
        Remove-Item -LiteralPath $stopped -Force
        Start-ScheduledTask -TaskName 'atk-serve' -TaskPath '\'
        $started = $true
    }
    Remove-Item -LiteralPath (Join-Path (Get-UpdateStoppedDirectory) 'atk-serve') -Force -ErrorAction Ignore
    return $started
}

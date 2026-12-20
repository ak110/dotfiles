# DesktopCommanderBridge・McpAuthProxyの停止と再開を、bootstrap、post-apply、`update_stopped.ps1`の共通の再開で共用する。  pyfltr: allow-comment
# 止めたことは`update_stopped.ps1`と同じ目印のファイルで渡す。停止の対象はタスクとその起動したプロセスの木に限る。  pyfltr: allow-comment
$DesktopCommanderMcpTaskNames = @('DesktopCommanderBridge', 'McpAuthProxy')
$DesktopCommanderMcpPorts = @{ DesktopCommanderBridge = 8010; McpAuthProxy = 8020 }
$DesktopCommanderMcpWaitSeconds = 30

function Get-DesktopCommanderMcpMarker {
    param([string]$Name)
    Join-Path (Join-Path $env:LOCALAPPDATA 'dotfiles\update-stopped') $Name
}

function Set-DesktopCommanderMcpMarker {
    [CmdletBinding(SupportsShouldProcess)]
    param([string]$Name)
    if (-not $PSCmdlet.ShouldProcess($Name, '停止の目印を記録')) { throw "停止の目印を記録できません: $Name" }
    $marker = Get-DesktopCommanderMcpMarker $Name
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $marker))
    [IO.File]::WriteAllText($marker, '')
}

function Get-DesktopCommanderMcpTaskFolder {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { return $null }
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    return $service.GetFolder('\')
}

# タスク名だけでは所有を判断できない。登録工程の単一の実行アクションと旧配置を区別する。  pyfltr: allow-comment
function Get-DesktopCommanderMcpDefinitionKind {
    param($Task, [string]$Name)
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        if ($Task.Definition.Principal.UserId -notin @($identity.Name, $identity.User.Value, $env:USERNAME)) { return }
    }
    $actions = @($Task.Definition.Actions)
    if ($actions.Count -ne 1 -or $actions[0].Type -ne 0) { return }
    $action = $actions[0]
    $role = switch ($Name) {
        'DesktopCommanderBridge' { 'bridge' }
        'McpAuthProxy' { 'proxy' }
        default { return }
    }
    $privateRoot = [regex]::Escape($env:LOCALAPPDATA.TrimEnd('\', '/'))
    if ($action.Path -match '\\pytools\\Scripts\\pythonw\.exe$' -or
        $action.Path -match ("^" + $privateRoot + '[\\/]dotfiles[\\/]mcp[\\/][0-9a-f]{20}[\\/]pythonw\.exe$')) {
        $prefix = "-m pytools.desktop_commander_mcp $role"
        if ($role -eq 'proxy' -and $action.Arguments -ceq $prefix) { return 'managed' }
        $path = '(?:"[^"]+"|[^\s"]+)'
        if ($role -eq 'bridge' -and $action.Arguments -cmatch (
            '^' + [regex]::Escape($prefix) + " --node $path --supergateway $path --desktop-commander $path$"
        )) { return 'managed' }
    }
    $scriptPath = "$env:USERPROFILE\services\mcp-auth-proxy\run_$role.pyw"
    if ($action.Path -eq 'C:\Python313\pythonw.exe' -and $action.Arguments -in $scriptPath, ('"' + $scriptPath + '"')) {
        return 'legacy'
    }
}

function Test-DesktopCommanderMcpDefinition {
    param($Task, [string]$Name)
    return (Get-DesktopCommanderMcpDefinitionKind $Task $Name) -in 'managed', 'legacy'
}

function Get-DesktopCommanderMcpPython {
    param($Task)
    Join-Path (Split-Path -Parent (@($Task.Definition.Actions)[0].Path)) 'python.exe'
}

function Assert-DesktopCommanderMcpMigration {
    param($Task)
    $legacy = Join-Path $env:USERPROFILE 'services\mcp-auth-proxy'
    if (-not (Test-Path -LiteralPath $legacy -PathType Container) -and
        (Get-DesktopCommanderMcpDefinitionKind $Task 'McpAuthProxy') -ne 'legacy') { return }
    $conf = $env:MCP_PROXY_CONF
    if (-not $conf) { $conf = '~/.config/mcp-auth-proxy' }
    if ($conf -eq '~') { $conf = $env:USERPROFILE }
    elseif ($conf -match '^~[\\/]') { $conf = Join-Path $env:USERPROFILE $conf.Substring(2) }
    try {
        $path = Join-Path $conf 'store.json'
        # PowerShellのJSON処理はBOMや末尾のカンマを許すため、移行元と同じPythonで検査する。  pyfltr: allow-comment
        $python = Get-DesktopCommanderMcpPython $Task
        $check = "import json, pathlib, sys; data = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')); sys.exit(not isinstance(data, dict))"
        & $python -I -S -c $check $path 2>$null
        if ($LASTEXITCODE -ne 0) { throw 'store.json' }
    } catch {
        throw '移行に必要な store.json を読み取れません。移行元かバックアップから復元し、update-dotfilesを再実行してください。'
    }
    foreach ($file in 'master_bearer', 'cookie_secret') {
        try {
            $value = Get-Content -LiteralPath (Join-Path $conf $file) -Encoding UTF8 -Raw -ErrorAction Stop
            if (-not [string]::IsNullOrWhiteSpace($value)) { continue }
        } catch {
            throw "移行に必要な $file を読めません。既存のファイルを確認してください。"
        }
        throw "移行に必要な $file が空です。既存のファイルを復元してください。"
    }
}

function Get-DesktopCommanderMcpRoot {
    param($Task)
    foreach ($instance in $Task.GetInstances(0)) {
        if ($instance.EnginePID -le 0) { throw 'タスクの起動元PIDを取得できません。' }
        [int]$instance.EnginePID
    }
}

function Get-DesktopCommanderMcpProcess {
    param([int]$Id)
    try {
        Get-Process -Id $Id -ErrorAction Stop
    } catch {
        if ($_.FullyQualifiedErrorId -notlike 'NoProcessFoundForGivenId,*') { throw }
    }
}

function Get-DesktopCommanderMcpProcessTree {
    param([int[]]$RootIds)
    $processes = @(Get-CimInstance Win32_Process -OperationTimeoutSec 30 -ErrorAction Stop)
    $found = @{}
    $queue = [System.Collections.Generic.Queue[object]]::new()
    foreach ($process in $processes) {
        if ($process.ProcessId -in $RootIds) {
            $found[$process.ProcessId] = $process
            $queue.Enqueue($process)
        }
    }
    while ($queue.Count) {
        $parent = $queue.Dequeue()
        foreach ($process in $processes) {
            if ($process.ParentProcessId -ne $parent.ProcessId -or $found.ContainsKey($process.ProcessId)) { continue }
            if ($null -eq $process.CreationDate -or $null -eq $parent.CreationDate) {
                if (-not (Get-DesktopCommanderMcpProcess $process.ProcessId)) { continue }
                $missing = if ($null -eq $parent.CreationDate) { $parent } else { $process }
                throw "PID=$($missing.ProcessId) のCreationDateがありません。"
            }
            # 親より古い子は、同じPIDを以前に使っていたプロセスの子である。  pyfltr: allow-comment
            if ($process.CreationDate -lt $parent.CreationDate) { continue }
            $found[$process.ProcessId] = $process
            $queue.Enqueue($process)
        }
    }
    $found.Values
}

function Open-DesktopCommanderMcpProcess {
    param($Listed)
    $id = $Listed.ProcessId
    $current = Get-DesktopCommanderMcpProcess $id
    if (-not $current) { return }
    # 時刻を比較する前にハンドルを保持し、停止と終了待ちにもこの個体を使う。  pyfltr: allow-comment
    try {
        if (-not $current.Handle) { throw "PID=$id のハンドルを取得できません。" }
        if ($current.HasExited) { return }
        $started = $current.StartTime
        if ($null -eq $started) { throw "PID=$id のStartTimeがありません。" }
        if ($null -eq $Listed.CreationDate) { throw "PID=$id のCreationDateがありません。" }
        # CIMの生成日時はマイクロ秒精度なので、100nsの末尾桁をそろえてPIDの再利用を見分ける。  pyfltr: allow-comment
        $started = $started.ToUniversalTime()
        if ($started.AddTicks(-($started.Ticks % 10)) -ne $Listed.CreationDate.ToUniversalTime()) { return }
        $current
        $current = $null
    } catch {
        if (Get-DesktopCommanderMcpProcess $id) { throw }
    } finally {
        if ($current) { $current.Dispose() }
    }
}

function Stop-DesktopCommanderMcpTask {
    [CmdletBinding(SupportsShouldProcess)]
    param($Task, [string]$Name)
    if (-not $PSCmdlet.ShouldProcess($Name, '常駐を停止')) { throw "常駐を停止できません: $Name" }
    $roots = @(Get-DesktopCommanderMcpRoot $Task)
    if (-not $roots.Count) { return }
    $targets = [System.Collections.Generic.List[object]]::new()
    try {
        foreach ($listed in Get-DesktopCommanderMcpProcessTree $roots) {
            $current = Open-DesktopCommanderMcpProcess $listed
            if ($current) { $targets.Add($current) }
        }
        $now = @(Get-DesktopCommanderMcpRoot $Task)
        if (-not $now.Count) { return }
        if ($now.Count -ne $roots.Count) { throw 'タスクのインスタンス数が変わりました。' }
        foreach ($id in $roots) {
            $root = $targets | Where-Object { $_.Id -eq $id }
            if ($id -notin $now -or -not $root -or $root.HasExited) { throw "起動元PID=$id の同一性を確認できません。" }
        }
        Set-DesktopCommanderMcpMarker $Name
        [void]$Task.Stop(0)
        foreach ($target in $targets) {
            if (-not $target.HasExited) {
                try { $target.Kill() } catch { if (-not $target.HasExited) { throw } }
            }
        }
        foreach ($target in $targets) {
            if (-not $target.WaitForExit(10000)) { throw "PID=$($target.Id) が停止しません。" }
        }
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while (@(Get-DesktopCommanderMcpRoot $Task).Count) {
            if ($timer.Elapsed.TotalSeconds -ge 10) { throw 'タスクが停止しません。' }
            Start-Sleep -Milliseconds 200
        }
        $Name
    } finally {
        foreach ($target in $targets) { $target.Dispose() }
    }
}

function Test-DesktopCommanderMcpListener {
    param($Task, [int]$Port)
    $roots = @(Get-DesktopCommanderMcpRoot $Task)
    if (-not $roots.Count) { return $false }
    $tree = @(Get-DesktopCommanderMcpProcessTree $roots)
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object {
        $_.LocalPort -eq $Port -and $_.LocalAddress -eq '127.0.0.1'
    })
    if (-not $listeners.Count) { return $false }
    foreach ($listed in $tree) {
        if ($listed.ProcessId -notin $listeners.OwningProcess) { continue }
        $owner = Open-DesktopCommanderMcpProcess $listed
        if (-not $owner) { continue }
        try {
            $now = @(Get-DesktopCommanderMcpRoot $Task)
            if ($now.Count -and -not ($roots | Where-Object { $_ -notin $now }) -and -not $owner.HasExited) {
                return $true
            }
        } finally {
            $owner.Dispose()
        }
    }
    return $false
}

function Test-DesktopCommanderMcpReady {
    $ErrorActionPreference = 'Stop'
    try {
        $folder = Get-DesktopCommanderMcpTaskFolder
        if (-not $folder) { return $false }
        foreach ($name in 'DesktopCommanderBridge', 'McpAuthProxy') {
            $task = $folder.GetTask($name)
            if ((Get-DesktopCommanderMcpDefinitionKind $task $name) -ne 'managed') { return $false }
            if (-not (Test-DesktopCommanderMcpListener $task $DesktopCommanderMcpPorts[$name])) { return $false }
        }
        return $true
    } catch {
        # 旧配置を消す条件なので、タスクがないときも照会に失敗したときも残す。  pyfltr: allow-comment
        return $false
    }
}

function Start-DesktopCommanderMcpTask {
    [CmdletBinding(SupportsShouldProcess)]
    param($Task, [string]$Name)
    if (-not $PSCmdlet.ShouldProcess($Name, '常駐を再開')) { throw "常駐を再開できません: $Name" }
    if (-not $Task.Enabled) { return }
    if (-not @(Get-DesktopCommanderMcpRoot $Task).Count) { [void]$Task.Run($null) }
    $port = $DesktopCommanderMcpPorts[$Name]
    $timer = [Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-DesktopCommanderMcpListener $Task $port)) {
        if ($timer.Elapsed.TotalSeconds -ge $DesktopCommanderMcpWaitSeconds) {
            throw "タスクによる127.0.0.1:$port の待ち受けを確認できません。"
        }
        Start-Sleep -Milliseconds 500
    }
    Remove-Item -LiteralPath (Get-DesktopCommanderMcpMarker $Name) -Force -ErrorAction Stop
    $Name
}

function Invoke-DesktopCommanderMcpTask {
    param([bool]$Resume, [System.Collections.Generic.List[string]]$Errors)
    $ErrorActionPreference = 'Stop'
    $failures = [System.Collections.Generic.List[string]]::new()
    $stage = 'タスクの照会'
    try {
        $folder = Get-DesktopCommanderMcpTaskFolder
        if (-not $folder) { return }
        if ($Resume) {
            $legacy = Join-Path $env:LOCALAPPDATA 'dotfiles\update-stopped\desktop-commander-mcp'
            if (Test-Path -LiteralPath $legacy) {
                # 旧目印は両方の起動を要求していた。両方に引き継いでから旧目印を消す。  pyfltr: allow-comment
                foreach ($name in $DesktopCommanderMcpTaskNames) { Set-DesktopCommanderMcpMarker $name }
                Remove-Item -LiteralPath $legacy -Force
            }
        }
        foreach ($name in $DesktopCommanderMcpTaskNames) {
            try {
                if ($Resume -and -not (Test-Path -LiteralPath (Get-DesktopCommanderMcpMarker $name))) { continue }
                $stage = 'タスクの照会'
                try { $task = $folder.GetTask($name) } catch {
                    if (-not $Resume -and $_.Exception.GetBaseException().HResult -eq -2147024894) { continue }
                    throw
                }
                if (-not (Test-DesktopCommanderMcpDefinition $task $name)) {
                    throw '同名の別のタスクを操作しないため、起動定義を確認してください。'
                }
                if ($name -eq 'McpAuthProxy') {
                    $stage = '移行前の設定確認'
                    Assert-DesktopCommanderMcpMigration $task
                }
                if ($Resume) {
                    $stage = '再開'
                    Start-DesktopCommanderMcpTask $task $name
                } else {
                    $stage = '停止'
                    Stop-DesktopCommanderMcpTask $task $name
                }
            } catch {
                $failures.Add("${name}: $stage (行$($_.InvocationInfo.ScriptLineNumber)): $_")
            }
        }
    } catch {
        $failures.Add("Desktop Commander MCP: $stage (行$($_.InvocationInfo.ScriptLineNumber)): $_")
    }
    if ($null -ne $Errors) { $Errors.AddRange($failures) }
    elseif ($failures.Count) { throw ($failures -join '; ') }
}

function Invoke-DesktopCommanderMcpStop {
    param([System.Collections.Generic.List[string]]$Errors)
    Invoke-DesktopCommanderMcpTask $false $Errors
}

function Invoke-DesktopCommanderMcpStart {
    param([System.Collections.Generic.List[string]]$Errors)
    Invoke-DesktopCommanderMcpTask $true $Errors
}

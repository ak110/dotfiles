# update-dotfilesが更新の間に止めた常駐を、止めた側によらず1か所で再開する。止めたことは常駐ごとの目印のファイルで渡す。  pyfltr: allow-comment
# 止める側は止める前に目印を書く。再開は、目印を読み、止めたものを全部起動し直して目印を消す。  pyfltr: allow-comment
# 再開はupdate-dotfilesの各層（cmd、bootstrap、更新本体、jobのworker）の終了時に呼ばれ、先に再開した層が目印を消すため二重に起動しない。  pyfltr: allow-comment
# 目印の場所は`libexec/update_stopped_services.py`、`libexec/desktop_commander_mcp.ps1`、`pytools/_internal/setup_media_remote.py`、`bin/update-dotfiles.cmd`と共有する。  pyfltr: allow-comment
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-UpdateStoppedDirectory { Join-Path $env:LOCALAPPDATA 'dotfiles\update-stopped' }

function Set-UpdateStoppedMarker([string]$Name) {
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
    $code = 'from pytools._internal.setup_media_remote import run; outcome=run(); print(outcome.failure or str()); raise SystemExit(bool(outcome.failure))'
    $output = @(& { $ErrorActionPreference = 'Continue'; & $python -c $code 2>&1 })
    if ($LASTEXITCODE -ne 0) { throw (($output | ForEach-Object { "$_" }) -join ' ').Trim() }
}

# 他のupdate-dotfilesが更新中なら、その回が止めたものを途中で起動しないよう再開を任せる。  pyfltr: allow-comment
# 更新本体のロック（filelockがファイルの先頭1バイトを排他する）を同じ範囲で取り、再開の間は保持する。  pyfltr: allow-comment
function Invoke-UpdateStoppedResume {
    $result = [pscustomobject]@{ Resumed = @(); Failures = @(); Busy = $false }
    $names = @(Get-UpdateStoppedName)
    if (-not $names.Count) { return $result }
    $lockPath = Join-Path $env:LOCALAPPDATA 'agent-toolkit\locks\update-dotfiles.lock'
    [void](New-Item -ItemType Directory -Force -Path (Split-Path -Parent $lockPath))
    $lock = [IO.File]::Open($lockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::ReadWrite)
    try {
        try { $lock.Lock(0, 1) } catch [IO.IOException] { $result.Busy = $true; return $result }
        try {
            foreach ($name in $names) {
                try {
                    switch ($name) {
                        'desktop-commander-mcp' {
                            . (Join-Path $PSScriptRoot 'desktop_commander_mcp.ps1')
                            $result.Resumed += @(Invoke-DesktopCommanderMcpStart)
                        }
                        'media-remote' {
                            Invoke-UpdateStoppedMediaRemoteStart
                            $result.Resumed += 'メディアリモコン'
                        }
                        # 知らない名前は新しい版が書いたものなので、その版の再開に任せて残す。  pyfltr: allow-comment
                        default { }
                    }
                } catch {
                    $result.Failures += "${name}: $_"
                }
            }
        } finally {
            $lock.Unlock(0, 1)
        }
    } finally {
        $lock.Dispose()
    }
    return $result
}

# 再開の結果をユーザーへ伝える。失敗しても更新の終了コードは変えない。  pyfltr: allow-comment
function Write-UpdateStoppedResumeResult($Result) {
    if ($Result.Busy) {
        [Console]::Error.WriteLine('他のupdate-dotfilesが更新中のため、止めた常駐の再開はその更新に任せます。')
    }
    if ($Result.Resumed.Count) {
        [Console]::Error.WriteLine("更新の間に止めた$($Result.Resumed -join '・')を再開しました。")
    }
    foreach ($failure in $Result.Failures) {
        [Console]::Error.WriteLine("更新の間に止めた常駐を再開できません（$failure）。update-dotfilesを再実行してください。")
    }
}

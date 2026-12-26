param([ValidateSet('full', 'minimal')][string]$Mode)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$missing = @()
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $missing += 'git' }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { $missing += 'uv' }
if ($missing.Count -gt 0) {
    Write-Error ("前提条件が未インストールです: {0}`n" -f ($missing -join ', ') +
        "README の「前提条件」セクションを参照してインストールしてください:`n" +
        "  https://github.com/ak110/dotfiles#前提条件")
}

if (-not (Get-Command chezmoi -ErrorAction SilentlyContinue)) {
    Write-Host 'chezmoi をインストールします...'
    winget install --id=twpayne.chezmoi -e --source=winget
    if ($LASTEXITCODE -ne 0) { throw "winget install が失敗しました (exit=$LASTEXITCODE)" }
    # wingetはレジストリのPATHへ導入先を足すが、実行中の端末のPATHは変わらない。 pyfltr: allow-comment(外部制約)
    $installedPath = @(
        $env:PATH
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
        [Environment]::GetEnvironmentVariable('Path', 'User')
        Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'
    )
    $env:PATH = ($installedPath | Where-Object { $_ }) -join [IO.Path]::PathSeparator
    if (-not (Get-Command chezmoi -ErrorAction SilentlyContinue)) {
        throw 'chezmoi を導入しましたが、導入先が見つかりません。新しい端末を開いて install.ps1 を再実行してください。'
    }
}

$dotfilesDir = Join-Path $env:USERPROFILE 'dotfiles'
if (-not (Test-Path $dotfilesDir)) {
    Write-Host "$dotfilesDir にリポジトリをクローンします..."
    git clone https://github.com/ak110/dotfiles.git $dotfilesDir
    if ($LASTEXITCODE -ne 0) { throw "git clone が失敗しました (exit=$LASTEXITCODE)" }
}

$modeArguments = @()
if ($Mode) { $modeArguments = @('--mode', $Mode) }
$modeScript = Join-Path $dotfilesDir 'agent-toolkit/agent_toolkit/_common/dotfiles_mode.py'
$selectedMode = & uv run --no-project --no-config --python 3.15 python $modeScript @modeArguments
if ($LASTEXITCODE -ne 0) { throw "モード設定に失敗しました (exit=$LASTEXITCODE)" }
$env:AGENT_TOOLKIT_CONFIG_DOTFILES_MODE = $selectedMode

$backupDir = Join-Path $env:USERPROFILE (".dotfiles-backup\{0}" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
$count = 0
$managed = & chezmoi managed --source=$dotfilesDir
if ($LASTEXITCODE -ne 0) { throw "chezmoi managed が失敗しました (exit=$LASTEXITCODE)" }
foreach ($target in $managed) {
    if (-not $target) { continue }
    $src = Join-Path $env:USERPROFILE $target
    if (-not (Test-Path $src -PathType Leaf)) { continue }
    $destDir = Join-Path $backupDir (Split-Path -Parent $target)
    if (-not (Test-Path $destDir)) {
        New-Item -ItemType Directory -Path $destDir -Force | Out-Null
    }
    Copy-Item -Path $src -Destination $destDir -Force
    $count++
}
if ($count -gt 0) {
    Write-Host "既存ファイル $count 件を $backupDir にバックアップしました"
}

chezmoi init --verbose --source=$dotfilesDir --apply
if ($LASTEXITCODE -ne 0) { throw "chezmoi init が失敗しました (exit=$LASTEXITCODE)" }

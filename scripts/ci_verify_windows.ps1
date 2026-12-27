Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-VerificationFailure([string]$message) {
  Write-Output "::error::${message}。修正後にRe-run failed jobsで再実行してください。"
  Get-Content -LiteralPath (Join-Path $PSScriptRoot "mistake_notice.txt") -Encoding UTF8
  exit 1
}

foreach ($required in '.config/agent-toolkit/rules/myprojects-common.md', '.ssh/authorized_keys') {
  if (-not (Test-Path -LiteralPath (Join-Path $env:USERPROFILE $required) -PathType Leaf)) {
    Write-VerificationFailure "${required}がありません。chezmoi適用ログと配布元を確認してください"
  }
}
$envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment')
if ($null -eq $envKey) {
  Write-VerificationFailure "ユーザーのEnvironmentレジストリキーがありません。post-applyの環境変数設定ログを確認してください"
}
try {
  $pathValue = $envKey.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
  if ($null -eq $pathValue) {
    Write-VerificationFailure "ユーザーのPathがありません。post-applyのPATH設定ログを確認してください"
  }
  $pathKind = $envKey.GetValueKind('Path')
} finally {
  $envKey.Close()
}
if ($pathValue -notlike '*%USERPROFILE%\dotfiles\bin*') {
  Write-VerificationFailure "ユーザーのPathに%USERPROFILE%\dotfiles\binがありません。post-applyのPATH設定ログを確認してください"
}
if ($pathKind -ne [Microsoft.Win32.RegistryValueKind]::ExpandString) {
  Write-VerificationFailure "ユーザーのPathがExpandString型ではありません。post-applyのPATH設定ログを確認してください"
}

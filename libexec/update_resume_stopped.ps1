Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
. (Join-Path $PSScriptRoot 'update_stopped.ps1')
try {
    Write-UpdateStoppedResumeResult (Invoke-UpdateStoppedResume)
} catch {
    [Console]::Error.WriteLine("更新の間に止めた常駐を再開できません: $_。update-dotfilesを再実行してください。")
    exit 1
}
exit 0

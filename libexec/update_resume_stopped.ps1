# update-dotfilesが更新の間に止めた常駐を再開する入口。cmd・更新本体・jobのworkerが終了時に起動する。  pyfltr: allow-comment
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

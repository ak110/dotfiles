# ssh-unelevatedの予定タスクが、ログオン中のユーザーの非昇格のtokenで実行する。
# 同じディレクトリのscript.ps1を実行し、出力をoutput.txtへ、終了コードをexit.txtへ残す。
param(
    # 予定タスクから起動されたことを示す。タスクのジョブの外で自身を起動し直し、その終了を待つ。
    [switch] $LeaveTaskJob,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{16}$')][string] $RunId
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$output = Join-Path $PSScriptRoot 'output.txt'
if ($LeaveTaskJob) {
    # タスクスケジューラーは、ユーザーのセッションで動く予定タスクのプロセスを共通の1つのジョブへ入れる。
    # そのジョブは子の切り離し（CREATE_BREAKAWAY_FROM_JOB）を許さないため、切り離して常駐させるプロセスの起動
    # （Codexのapp-server daemonなど）がアクセス拒否で失敗する。WMIで切り離しを指定して起動したプロセスは
    # どのジョブにも属さず、ユーザーが端末から実行した場合と同じくジョブに縛られずにスクリプトを実行できる（2026年11月19日、sthenoで観測）。
    try {
        $startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ CreateFlags = [uint32] 0x01000000 }
        $created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine = "conhost.exe --headless powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$PSCommandPath`" -RunId $RunId"
            CurrentDirectory = [Environment]::CurrentDirectory
            ProcessStartupInformation = $startup
        }
        if ($created.ReturnValue -ne 0) {
            throw "Win32_Process.Createが$($created.ReturnValue)を返した"
        }
    } catch {
        "ssh-unelevated: 予定タスクのジョブの外でスクリプトを起動できなかった: $_" | Out-File -LiteralPath $output -Encoding utf8 -Width 4096
        exit 1
    }
    # 既に終わっていれば待つものは無い。
    Wait-Process -Id $created.ProcessId -ErrorAction SilentlyContinue
    # 起動したconhost.exeだけが先に終わってもrunner本体（その子）は動き続けるため、ここで終わるとタスクが終了コードの記録より先に終わる。  pyfltr: allow-comment
    # 呼出側が結果を回収できなくなるので（2026年12月11日、sthenoで再現）、runner本体がexit.txtを書くか終了するまで待つ。  pyfltr: allow-comment
    $exitFile = Join-Path $PSScriptRoot 'exit.txt'
    while (-not (Test-Path -LiteralPath $exitFile)) {
        $inner = @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'powershell.exe'" | Where-Object {
                $_.CommandLine -and $_.CommandLine.Contains($PSCommandPath) -and -not $_.CommandLine.Contains('-LeaveTaskJob')
            })
        if ($inner.Count -eq 0) {
            break
        }
        Wait-Process -Id ($inner | ForEach-Object { $_.ProcessId }) -Timeout 5 -ErrorAction SilentlyContinue
    }
    exit 0
}
$scriptPath = Join-Path $PSScriptRoot 'script.ps1'
$startFile = Join-Path $PSScriptRoot 'started.txt'
Set-Content -LiteralPath "$startFile.tmp" -Value $RunId -Encoding ascii
Move-Item -LiteralPath "$startFile.tmp" -Destination $startFile
# スクリプトは別プロセスで起動し、出力をOSの水準でファイルへつなぐ（プロセス内でリダイレクトすると、5.1はStopのスクリプトを外部コマンドの標準エラーの1行目で止める）。  pyfltr: allow-comment
# 包みは-Fileで起動し（-EncodedCommandでは5.1がエラーをCLIXMLで書く）、コンソールのUTF-8化は子の中で行う（起動前に変えると5.1の表示言語が英語になる）。  pyfltr: allow-comment
$wrapperPath = Join-Path $PSScriptRoot 'wrapper.ps1'
$wrapper = @'
param([string] $ScriptPath)
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
$OutputEncoding = New-Object Text.UTF8Encoding $false
Set-StrictMode -Off
$ErrorActionPreference = 'Continue'
try {
    & $ScriptPath | Out-String -Stream -Width 4096
    $code = if (Test-Path variable:global:LASTEXITCODE) { $global:LASTEXITCODE } else { 0 }
} catch {
    [Console]::Error.Write(($_ | Out-String -Width 4096))
    $code = 1
}
exit $code
'@
[IO.File]::WriteAllText($wrapperPath, $wrapper, (New-Object Text.UTF8Encoding $true))
$shell = (Get-Process -Id $PID).Path
$options = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File'
$start = New-Object Diagnostics.ProcessStartInfo
$start.UseShellExecute = $false
# 標準入力は閉じた空のパイプにする。コンソールやNULへつなぐと、入力を待つ対話型プログラムが読み取りの失敗を繰り返し、  pyfltr: allow-comment
# スクリプトの終了後も出力を書き続ける（2026年12月22日、sthenoの引数なしのPython 3.13で観測）。  pyfltr: allow-comment
$start.RedirectStandardInput = $true
$start.WorkingDirectory = [Environment]::CurrentDirectory
if ($env:OS -eq 'Windows_NT') {
    $start.FileName = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $start.Arguments = "/d /s /c `"`"$shell`" $options `"$wrapperPath`" -ScriptPath `"$scriptPath`" > `"$output`" 2>&1`""
} else {
    $start.FileName = '/bin/sh'
    foreach ($argument in @('-c', "exec `"`$0`" $options `"`$1`" -ScriptPath `"`$2`" > `"`$3`" 2>&1", $shell, $wrapperPath, $scriptPath, $output)) {
        $start.ArgumentList.Add($argument)
    }
}
try {
    $child = [Diagnostics.Process]::Start($start)
    # StandardInputを閉じると、入力の文字コードがUTF-8の時にBOMを書くため、元のストリームを閉じる。  pyfltr: allow-comment
    $child.StandardInput.BaseStream.Dispose()
    $child.WaitForExit()
    $code = $child.ExitCode
} catch {
    $_ | Out-File -LiteralPath $output -Encoding utf8 -Width 4096 -Append
    $code = 1
}
# 待っている側が書きかけの値を読まないよう、書き終えてから名前を付ける。
$exitFile = Join-Path $PSScriptRoot 'exit.txt'
Set-Content -LiteralPath "$exitFile.tmp" -Value "$RunId $code" -Encoding ascii
Move-Item -LiteralPath "$exitFile.tmp" -Destination $exitFile

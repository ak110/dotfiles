Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$root = Split-Path -Parent $PSScriptRoot
$scriptPath = Join-Path $root 'agent_toolkit/atk.py'
$launch = Join-Path $root 'scripts/launch.py'
$localCacheHome = $env:LOCALAPPDATA
if (-not $localCacheHome) {
    $localCacheHome = [Environment]::GetFolderPath('LocalApplicationData')
}
$cache = Join-Path $localCacheHome 'agent-toolkit/Cache/launch-uv-cache'
$arguments = @($args)
# PowerShell treats a native argument equal to --% as syntax, even when splatted.
# Pass the argument file to the native binder. pyfltr: allow-comment(外部制約)
$bootstrap = @'
import json, runpy, sys
from pathlib import Path
launch, target, arguments = sys.argv[1:]
sys.path.insert(0, str(Path(launch).parent))
sys.argv = [launch, '--prepare-if-missing', target, *json.loads(Path(arguments).read_text(encoding='utf-8'))]
runpy.run_path(launch, run_name='__main__')
'@
$hasInput = $MyInvocation.ExpectingInput
$argumentsFile = [IO.Path]::GetTempFileName()
# Windows PowerShell 5.1 pipes text in the global encoding (ASCII), and 'Stop' ends at redirected stderr.
# pyfltr: allow-comment(外部制約)
$callerEncoding = $global:OutputEncoding
$global:OutputEncoding = New-Object Text.UTF8Encoding $false
$ErrorActionPreference = 'Continue'
try {
    # In a UTF-8 console, 5.1 puts a BOM before the piped text. Same code page, so it is not restored.
    # pyfltr: allow-comment(外部制約)
    if ($hasInput -and [Console]::InputEncoding.GetPreamble().Length) {
        [Console]::InputEncoding = New-Object Text.UTF8Encoding $false
    }
    $launcher = Join-Path $env:USERPROFILE '.local/bin/atk-launcher.exe'
    if (Test-Path -LiteralPath $launcher -PathType Leaf) {
        $launchArguments = @('--prepare-if-missing', $scriptPath) + $arguments
        [IO.File]::WriteAllText($argumentsFile, (ConvertTo-Json -Compress -InputObject ([string[]]$launchArguments)))
        if ($hasInput) {
            $input | & $launcher $root --argv-json $argumentsFile
        } else {
            & $launcher $root --argv-json $argumentsFile
        }
        exit $LASTEXITCODE
    }
    [IO.File]::WriteAllText($argumentsFile, (ConvertTo-Json -Compress -InputObject ([string[]]$arguments)))
    $uvArguments = @('run', '--cache-dir', $cache, '--no-config', '--no-project', '--python', '3.15')
    $uvArguments += @('python', '-P', '-c', $bootstrap, $launch, $scriptPath, $argumentsFile)
    if ($hasInput) {
        $input | uv.exe @uvArguments
    } else {
        uv.exe @uvArguments
    }
    exit $LASTEXITCODE
} catch {
    $global:LASTEXITCODE = 1
    throw
} finally {
    $global:OutputEncoding = $callerEncoding
    Remove-Item -LiteralPath $argumentsFile -Force
}

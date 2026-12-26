#!/bin/bash
# python-lint-other のコンテナーには pwsh が無く、このスクリプトは検査を省いて成功する。
# 全件は、pwshを持つtest-linuxがscripts/ci_powershell_lint.shで検査する。
# pyfltr: allow-comment(外部制約)
set -eu

if (($# == 0)); then
    echo "使い方: scripts/run-psscriptanalyzer.sh <検査する.ps1ファイル> ..." >&2
    exit 2
fi

if ! command -v pwsh >/dev/null 2>&1; then
    echo "pwshが見つからないためPSScriptAnalyzerを省略します。次の操作: Ubuntu/Debianではmake setup-pwshで導入し、scripts/run-psscriptanalyzer.shを同じ対象へ再実行してください。" >&2
    exit 0
fi

# pwsh の `-Command` は残りの引数をスクリプト本文に連結するため `-- "$@"` で追加引数を渡すことができない。
# pyfltr: allow-comment(外部制約)
paths=""
for f in "$@"; do
    esc=${f//\'/\'\'}
    paths+="'$esc',"
done
paths=${paths%,}

settings_arg=""
if [ -f "$(pwd)/PSScriptAnalyzerSettings.psd1" ]; then
    settings_esc=${PWD//\'/\'\'}
    settings_arg="-Settings '$settings_esc/PSScriptAnalyzerSettings.psd1'"
fi

exec pwsh -NoProfile -NonInteractive -Command "
    \$ErrorActionPreference = 'Stop'
    if (-not (Get-Module -ListAvailable -Name PSScriptAnalyzer)) {
        Install-Module -Name PSScriptAnalyzer -Scope CurrentUser -Force -SkipPublisherCheck | Out-Null
    }
    Import-Module PSScriptAnalyzer
    # Invoke-ScriptAnalyzer -Path は String 単体しか受け取れないため、ファイルごとに実行する。
    \$results = @($paths) | ForEach-Object { Invoke-ScriptAnalyzer -Path \$_ -Severity @('Error','Warning') $settings_arg }
    if (\$results) {
        \$results | Format-Table -AutoSize
        exit 1
    }
"

#!/usr/bin/env bash
# 追跡するPowerShellスクリプトを全件検査する。pwshが無ければ、検査を省かずに失敗する。  pyfltr: allow-comment
set -euo pipefail

pwsh -NoProfile -NonInteractive -Command 'Import-Module PSScriptAnalyzer -ErrorAction Stop'
mapfile -d '' -t scripts < <(git ls-files -z -- '*.ps1')
mapfile -d '' -t templates < <(git ls-files -z -- '*.ps1.tmpl')
if [[ ${#scripts[@]} == 0 ]]; then
    echo "検査するPowerShellスクリプトが見つかりません。checkoutとリポジトリの構成を確認してください。" >&2
    exit 1
fi
bash scripts/run-psscriptanalyzer.sh "${scripts[@]}"
if [[ ${#templates[@]} != 0 ]]; then
    bash scripts/check-templates.sh "${templates[@]}"
fi
echo "検査したファイル: .ps1 ${#scripts[@]}件、.ps1.tmpl ${#templates[@]}件"

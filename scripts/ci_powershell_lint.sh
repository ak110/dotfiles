#!/usr/bin/env bash
set -euo pipefail

pwsh -NoProfile -NonInteractive -Command 'Import-Module PSScriptAnalyzer -ErrorAction Stop'
files=$(mktemp)
trap 'rm -f -- "$files"' EXIT
git ls-files -z -- '*.ps1' >"$files"
mapfile -d '' -t scripts <"$files"
git ls-files -z -- '*.ps1.tmpl' >"$files"
mapfile -d '' -t templates <"$files"
if [[ ${#scripts[@]} == 0 ]]; then
    echo "検査するPowerShellスクリプトが見つかりません。チェックアウトとリポジトリの構成を確認してください。" >&2
    exit 1
fi
bash scripts/run-psscriptanalyzer.sh "${scripts[@]}"
if [[ ${#templates[@]} != 0 ]]; then
    bash scripts/check-templates.sh "${templates[@]}"
fi
echo "検査したファイル: .ps1 ${#scripts[@]}件、.ps1.tmpl ${#templates[@]}件"

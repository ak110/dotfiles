#!/usr/bin/env bash
set -euo pipefail

phase=$1
limit=$2
shift 2
destination="$RUNNER_TEMP/linux-diagnostics"
mkdir -p "$destination"
raw=$(mktemp "$RUNNER_TEMP/linux-phase.XXXXXXXX")
trap 'rm -f -- "$raw"' EXIT

start=$SECONDS
echo "工程開始: $phase (上限=$limit)"
code=0
timeout --kill-after=10s "$limit" "$@" >"$raw" 2>&1 || code=$?
printf '工程結果: %s 所要=%s秒 終了コード=%s 上限=%s\n' "$phase" "$((SECONDS - start))" "$code" "$limit"
printf '工程結果: %s 所要=%s秒 終了コード=%s 上限=%s\n' "$phase" "$((SECONDS - start))" "$code" "$limit" >>"$raw"

if ! python3 "$(dirname -- "${BASH_SOURCE[0]}")/ci_copy_diagnostic.py" "$raw" "$destination/$phase.log"; then
    echo "::error::診断の伏字化に失敗しました: $phase"
    if [[ $code == 0 ]]; then
        code=1
    fi
else
    cat -- "$destination/$phase.log"
fi
exit "$code"

#!/usr/bin/env bash
# 使い方: ci_pytest_impact.sh JUNIT INDEX/COUNT 試験... 前のrunの記録から影響する試験だけを実行し、無ければ記録し直す。  pyfltr: allow-comment
# PYTEST_RECORD=trueでは選定せずに全件を記録し、記録を成果物にするよう`impact_record=true`を出す（developのpush）。  pyfltr: allow-comment
set -euo pipefail
junit=$1
shard=$2
shift 2
shard_args=()
if [[ "$shard" != 1/1 ]]; then
    shard_args=("--test-shard=$shard")
fi
uv sync --frozen --all-groups --all-extras
if [[ "${PYTEST_RECORD:-}" != true && -s .testscope/map.json ]]; then
    rc=0
    selected="$RUNNER_TEMP/pytest-selected"
    UV_NO_SYNC=true uv run --frozen python scripts/ci_pytest_select.py "${shard_args[@]}" "$@" >"$selected" || rc=$?
    if ((rc == 0)); then
        if [[ ! -s "$selected" ]]; then
            printf '<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"></testsuites>\n' >"$junit"
            exit 0
        fi
        TESTSCOPE=off UV_NO_SYNC=true uv run --frozen pytest -v --junitxml="$junit" --maxfail=0 "@$selected"
        # 選んだ重要経路の試験がskip・未実行なら、経路の識別子と直し方を出して失敗する。  pyfltr: allow-comment
        UV_NO_SYNC=true uv run --frozen python scripts/golden_paths.py check-junit "$junit" --selected "$selected"
        exit
    fi
    test "$rc" -eq 3
fi
rm -rf -- .testscope
UV_NO_SYNC=true uv run --frozen pytest -p agent_toolkit._testing.impact_boundary -v --junitxml="$junit" --maxfail=0 \
    --testscope-record "${shard_args[@]}" "$@"
UV_NO_SYNC=true uv run --frozen python scripts/golden_paths.py check-junit "$junit"
test -s .testscope/map.json
test -s .testscope/boundary.json
test -s .testscope/modes.json
if [[ "${PYTEST_RECORD:-}" == true ]]; then
    echo "impact_record=true" >>"$GITHUB_OUTPUT"
else
    echo "impact_baseline=true" >>"$GITHUB_OUTPUT"
fi

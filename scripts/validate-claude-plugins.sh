#!/bin/bash
set -eu

failed=0
resolved=()
for file in "$@"; do
    target="$file"
    if [[ "$file" != *.json ]]; then
        dir=$(dirname -- "$file")
        while [[ ! -f "$dir/.claude-plugin/plugin.json" ]]; do
            parent=$(dirname -- "$dir")
            if [[ "$parent" == "$dir" ]]; then
                echo "$file の検証先が見つかりません。親ディレクトリの.claude-plugin/plugin.jsonを確認してください。" >&2
                failed=1
                continue 2
            fi
            dir="$parent"
        done
        target="$dir/.claude-plugin/plugin.json"
    fi
    duplicate=false
    for seen in "${resolved[@]}"; do
        if [[ "$seen" == "$target" ]]; then
            duplicate=true
            break
        fi
    done
    if [[ "$duplicate" == false ]]; then
        resolved+=("$target")
    fi
done

for file in "${resolved[@]}"; do
    claude plugin validate --strict "$file" || failed=1
done
exit "$failed"

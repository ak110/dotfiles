#!/bin/bash
set -eu

# .d.tsなどの補助ファイルが渡されたときは親の.claude-plugin/plugin.jsonへ解決し、重複を除いて検証する。  pyfltr: allow-comment
resolved=()
for file in "$@"; do
    target="$file"
    if [[ "$file" != *.json ]]; then
        dir=$(dirname "$file")
        while [[ "$dir" != "/" && "$dir" != "." ]]; do
            if [[ -f "$dir/.claude-plugin/plugin.json" ]]; then
                target="$dir/.claude-plugin/plugin.json"
                break
            fi
            parent=$(dirname "$dir")
            [[ "$parent" == "$dir" ]] && break
            dir="$parent"
        done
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
    claude plugin validate --strict "$file"
done

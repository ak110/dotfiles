#!/bin/bash
# Windows PowerShell 5.1 は BOM なし UTF-8 ファイルを Shift-JIS として誤読し、日本語メッセージが文字化けする。
# pyfltr: allow-comment(外部制約)
set -eu

fail=0
bom=$'\xef\xbb\xbf'

for file in "$@"; do
    head=$(head -c 3 "$file")
    if [ "$head" != "$bom" ]; then
        echo "FAIL: $file に UTF-8 BOM がありません。次の操作: このファイルをUTF-8 BOM付きで保存し直し、scripts/check-ps1-bom.shを再実行してください。" >&2
        fail=1
    fi
done

exit $fail

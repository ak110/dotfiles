#!/bin/bash
set -euo pipefail

dir="${1:-.}"

if ! git -C "$dir" ls-files -z --cached --others --exclude-standard -- '*.cmd' | uv run --frozen python -c "
import os
import pathlib
import sys

sys.stdout.reconfigure(encoding='utf-8')
root = pathlib.Path(sys.argv[1])
paths = [root / os.fsdecode(name) for name in sys.stdin.buffer.read().split(b'\0') if name]
errors = 0
for path in paths:
    if not path.is_file():
        continue
    try:
        path.read_bytes().decode('cp932')
    except UnicodeDecodeError as e:
        errors += 1
        print(f'{path}: {e}。次の操作: このファイルをCP932で保存し直し、scripts/check-cmd-encoding.shを再実行してください。')
sys.exit(1 if errors else 0)
" "$dir"; then
    echo "ERROR: CMDファイルの文字コードを確認できない。次の操作: 上の診断に従ってCP932で保存し直すかGitとuvの失敗を直し、scripts/check-cmd-encoding.shを再実行してください。"
    cat "$(dirname "${BASH_SOURCE[0]}")/mistake_notice.txt" >&2
    exit 1
fi

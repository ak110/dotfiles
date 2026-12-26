#!/bin/bash
set -eu

if ! command -v chezmoi >/dev/null 2>&1; then
    echo "chezmoiが見つからないためテンプレート検証を省略します。次の操作: mise use --global chezmoi@latestで導入し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
    exit 0
fi

fail=0
tmpdir="$(mktemp --directory)"
trap 'rm -rf "$tmpdir"' EXIT

# .chezmoiroot を読み取り、working-tree と source を明示指定することでchezmoi のデフォルト source
# (~/.local/share/chezmoi) に依存せず検証する（CI など chezmoi init 未実施の環境でも動作させるため）。
# pyfltr: allow-comment(判断の理由)
working_tree="$(pwd)"
if [ -f "$working_tree/.chezmoiroot" ]; then
    source_dir="$working_tree/$(cat "$working_tree/.chezmoiroot")"
else
    source_dir="$working_tree"
fi

for file in "$@"; do
    base=$(basename "$file")
    rendered="$tmpdir/$base.rendered"
    errfile="$tmpdir/err"

    if ! chezmoi execute-template --init \
        --source="$source_dir" \
        --working-tree="$working_tree" \
        <"$file" >"$rendered" 2>"$errfile"; then
        echo "FAIL [chezmoi template]: $file。次の操作: この原本のテンプレート構文を修正し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
        cat "$errfile" >&2
        fail=1
        continue
    fi

    case "$file" in
    *.sh.tmpl)
        if ! bash -n "$rendered" 2>"$errfile"; then
            echo "FAIL [bash -n]: $file。次の操作: この原本のBash構文を修正し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
            cat "$errfile" >&2
            fail=1
            continue
        fi
        if command -v shellcheck >/dev/null 2>&1; then
            if ! shellcheck --severity=error "$rendered" >"$errfile" 2>&1; then
                echo "FAIL [shellcheck on rendered $file]: 次の操作: 以下のShellCheck診断を原本へ反映し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
                cat "$errfile" >&2
                fail=1
            fi
        fi
        ;;
    *.ps1.tmpl)
        if command -v pwsh >/dev/null 2>&1; then
            if ! RENDERED_TEMPLATE="$rendered" pwsh -NoProfile -NonInteractive -Command "
                    \$ErrorActionPreference = 'Stop'
                    \$tokens = \$null
                    \$errors = \$null
                    [System.Management.Automation.Language.Parser]::ParseFile(\$env:RENDERED_TEMPLATE, [ref]\$tokens, [ref]\$errors) | Out-Null
                    if (\$errors) {
                        \$errors | ForEach-Object { Write-Error \$_.Message }
                        exit 1
                    }
                " 2>"$errfile"; then
                echo "FAIL [pwsh parse]: $file。次の操作: この原本のPowerShell構文を修正し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
                cat "$errfile" >&2
                fail=1
            fi
        fi
        ;;
    esac
done

if [ "$fail" -ne 0 ]; then
    cat "$(dirname "${BASH_SOURCE[0]}")/mistake_notice.txt" >&2
fi
exit $fail

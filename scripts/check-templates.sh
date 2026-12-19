#!/bin/bash
# chezmoi template (.sh.tmpl / .ps1.tmpl) の構文検証と展開後の言語別チェック。
#
# Step 1: chezmoi execute-template --init でテンプレート構文エラーを検出し展開する
# Step 2: 展開結果を言語別にチェックする
#   - .sh.tmpl  → bash -n (必須) + shellcheck (WARN、導入済みの場合のみ)
#   - .ps1.tmpl → pwsh の Parser (導入済みの場合のみ)
#
# 未定義変数はダミーに置換されるため、shellcheck / PSScriptAnalyzer の
# 指摘は参考情報扱いとする。構文エラーのみを確実に検出することが目的。
set -eu

if ! command -v chezmoi >/dev/null 2>&1; then
    echo "chezmoiが見つからないためテンプレート検証を省略します。次の操作: mise use --global chezmoi@latestで導入し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
    exit 0
fi

fail=0
tmpdir="$(mktemp --directory)"
trap 'rm -rf "$tmpdir"' EXIT

# pre-commit はリポジトリルートから呼び出される前提。
# .chezmoiroot を読み取り、working-tree と source を明示指定することで
# chezmoi のデフォルト source (~/.local/share/chezmoi) に依存せず検証する
# （CI など chezmoi init 未実施の環境でも動作させるため）。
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

    # Step 1: chezmoi template 構文チェック + 展開
    if ! chezmoi execute-template --init \
        --source="$source_dir" \
        --working-tree="$working_tree" \
        <"$file" >"$rendered" 2>"$errfile"; then
        echo "FAIL [chezmoi template]: $file。次の操作: この原本のテンプレート構文を修正し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
        cat "$errfile" >&2
        fail=1
        continue
    fi

    # Step 2: 展開後の言語別チェック
    case "$file" in
    *.sh.tmpl)
        if ! bash -n "$rendered" 2>"$errfile"; then
            echo "FAIL [bash -n]: $file。次の操作: この原本のBash構文を修正し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
            cat "$errfile" >&2
            fail=1
            continue
        fi
        if command -v shellcheck >/dev/null 2>&1; then
            # 展開後ファイルはダミー変数による誤検出が生じやすいため WARN 扱いとする
            if ! shellcheck --severity=error "$rendered" 2>"$errfile"; then
                echo "FAIL [shellcheck on rendered $file]: 次の操作: 以下のShellCheck診断を原本へ反映し、scripts/check-templates.shを同じ対象へ再実行してください。" >&2
                cat "$errfile" >&2
                fail=1
            fi
        fi
        ;;
    *.ps1.tmpl)
        if command -v pwsh >/dev/null 2>&1; then
            # pwsh の Parser で構文チェックだけを実行する。
            if ! pwsh -NoProfile -NonInteractive -Command "
                    \$ErrorActionPreference = 'Stop'
                    \$tokens = \$null
                    \$errors = \$null
                    [System.Management.Automation.Language.Parser]::ParseFile('$rendered', [ref]\$tokens, [ref]\$errors) | Out-Null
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

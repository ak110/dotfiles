# PowerShell

`.ps1`スクリプトの改行・BOM、カルチャ非依存比較、外部コマンドエラー処理、COM操作の不具合を防ぐ基準を示す（PSScriptAnalyzer診断と併用する）。

## 改行・BOMと基本スタイル

- 改行とBOMは対象ランタイム・配布先・`.gitattributes`（CRLF統一は`*.ps1 text eol=crlf`）から決め、編集は`agent-basics:coding-standards/SKILL.md`「文字の扱い」の改行・BOM保全に従う。
  Windows PowerShell 5.1で動く非ASCIIスクリプトはACP誤読を防ぐためBOM付きUTF-8で保存する。
- 先頭で`Set-StrictMode -Version Latest`と`$ErrorActionPreference = 'Stop'`を設定し、関数名は承認動詞の`Verb-Noun`（PascalCase）、変数名はcamelCaseにする。
- PowerShell 7.7では引数なし`ToUpper()`/`ToLower()`、`-like`/`-match`/`-replace`/`-split`、`switch -Wildcard`/`-Regex`等がカルチャ依存になる。
  `Select-String`・`Group-Object`・`IgnoreCase`単独正規表現も同じ差があるため、機械向け文字列の比較には`[StringComparison]::OrdinalIgnoreCase`等を使う。
  文字有無差が不要なら`-eq`/`-in`/`-contains`/通常`switch`、正規表現は`IgnoreCase, CultureInvariant`、変換は`ToUpperInvariant()`/`ToLowerInvariant()`を選ぶ（同一大小文字の比較は変えない）。

## エラーハンドリングとCOM操作

- 非終了エラー捕捉には`-ErrorAction Stop`を付け、外部コマンドは`Stop`でも非0終了が例外にならないため直後に`$LASTEXITCODE`を判定して失敗時は`throw`する。
- Windows PowerShell 5.1では外部コマンドの標準エラーをPowerShell側へリダイレクト（`2>&1`・`2>$null`等）すると`Stop`下で1行目で`NativeCommandError`例外になる（7.2以降は非発生）。
  該当呼び出し区間だけ`$ErrorActionPreference = 'Continue'`にして`$LASTEXITCODE`で成否判定するか、OSファイル・パイプ直結にする。
- 共有Office文書のCOM操作では途中失敗時の空行同期等を防ぐため変更前に`AutoSaveOn`等の自動保存状態を確かめる（`agent-basics:writing-standards/references/artifact-writing.md`参照）。
  PowerShell 5.1の遅延バインディングや`dynamic`で起きる`DISP_E_TYPEMISMATCH`（`0x80020005`）を避けるため、PIAが使える環境では`Add-Type -ReferencedAssemblies`で早期バインディング呼び出しにする。

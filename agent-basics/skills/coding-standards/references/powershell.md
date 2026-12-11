# PowerShell

本書は、`.ps1`などを書く・直す時、改行・BOMを決める時、COMを操作する時に、実行するPowerShellのバージョンで、改行とBOM、エラー処理、COMの解放を誤らないための基準と、その仕様と例を持つ。

PSScriptAnalyzerが導入されていれば、対象バージョンで実際の誤りを示すか確かめて直す。

- `.ps1`の改行とBOMは、対応するランタイム、配布先、リポジトリの属性（`.gitattributes`）から決め、既存のファイルの形式だけで決めない。
  改行をCRLFにそろえるときは`.gitattributes`で`*.ps1 text eol=crlf`を指定する。
- Windows PowerShell 5.1で動かす非ASCII文字を含むスクリプトはBOM付きのUTF-8で保存する（`PSUseBOMForUnicodeEncodedFile`）。
  Windows PowerShell 5.1は、BOMのないファイルをANSIコードページで読む。
- 編集ツールは、決めた改行とBOMを保てるものを選ぶ（`agent-basics:coding-standards/SKILL.md`「書込ツールの改行・BOM保全」）。

## 基本スタイル

- PowerShell 7.7では、引数なしの`.ToUpper()`・`.ToLower()`、`-like`・`-match`・`-replace`・`-split`の大小文字の扱いがカルチャで変わる。
  `switch -Wildcard`・`switch -Regex`、`Select-String`、`Group-Object`、`[regex]`の`IgnoreCase`単独指定でも同じ差を観測した。
  カルチャに依存する変換や比較は人が読む文に限る。
- 機械向けの文字列を大小文字を区別せず比較するときは、`-eq`・`-in`・`-contains`、通常の`switch`かハッシュテーブルのキー、`[StringComparison]::OrdinalIgnoreCase`を指定した.NETの比較を使う。
  文字の有無も区別する序数の一致が必要なら、比較演算子ではなく`OrdinalIgnoreCase`を選ぶ。
  ハッシュテーブルも、キーに求める同値の規則を確かめて比較器を選ぶ。
  正規表現なら`IgnoreCase, CultureInvariant`、変換なら`.ToUpperInvariant()`・`.ToLowerInvariant()`を選ぶ。
  同じ大小文字で比較する入力では、`-like`・`-match`をこの理由だけで変えない。
- 先頭で`Set-StrictMode -Version Latest`と`$ErrorActionPreference = 'Stop'`を設定する。
  Windows PowerShell 5.1では外部コマンドの標準エラーで止まる条件があり、本書「エラーハンドリング」で扱う。
- 関数名は承認済みの動詞のVerb-Noun形式（PascalCase。`PSUseApprovedVerbs`）、変数名はcamelCaseにする。

## エラーハンドリング

- 捕捉したい非終了エラーは`-ErrorAction Stop`で例外にする。
- 外部の実行ファイルを実行した直後は`$LASTEXITCODE`を確かめ、0以外なら`throw`する（失敗を許す呼び出しは省いてよい）。
  外部コマンドの0以外の終了は`$ErrorActionPreference = 'Stop'`でも例外にならず、`$LASTEXITCODE`だけに残る。
- Windows PowerShell 5.1では、外部コマンドの標準エラーがPowerShellのストリームへリダイレクトされると、各行が`NativeCommandError`のエラーレコードになり、`Stop`では最初の1行で例外になる。
  リダイレクトには、スクリプト内の`2>&1`・`2>$null`・`*>&1`のほか、呼び出し側がスクリプトをプロセス内で呼んでその出力をリダイレクトする場合を含む。
  標準エラーがOSのパイプやファイルへ直接つながる場合と、PowerShell 7.2以降では起きない。
  標準エラーを出しうる外部コマンドの呼び出しは、関数やスクリプトブロックの中で`$ErrorActionPreference = 'Continue'`にするなど、その範囲だけ`Continue`にして成否を`$LASTEXITCODE`で判定する（リダイレクトをやめる方法でもよい）。

## COM操作

- 共有Office文書では、最初の変更前に対象のアプリと保存先で自動保存・同期の状態を確かめる。
  例えばExcelでは対象ブックの`AutoSaveOn`を行の追加より先に確認する。
  後続のCOM呼び出しが失敗しても、明示的な保存を待たずに空行が同期されうる。
  編集先の選択と設定の復元は、artifact-writingの共有Office文書の基準に従う。
- PowerShell 5.1のCOMの遅延バインディングでは、型変換のエラーや`DISP_E_TYPEMISMATCH`（HRESULT `0x80020005`。例: `型 "int" の "2" 値を型 "Object" に変換できません`）が起きることがある。
- `Type.InvokeMember`、`[Type]::Missing`による省略時の引数の補完、C#の`dynamic`も同じ内部の仕組みを経由し、同じく失敗する。
- OfficeなどのPIA（Primary Interop Assembly）を使える環境では、早期バインディングで呼ぶ。
  `Add-Type -ReferencedAssemblies @('Microsoft.Office.Interop.PowerPoint', 'Office')`でC#の補助コードをコンパイルし、PIAの型へキャストする。

## 仕様と例

Windows PowerShell 5.1はBOMのないファイルをANSIコードページで読む。
PowerShell 7.7では`.ToUpper()`・`.ToLower()`、`-like`・`-match`・`-replace`・`-split`でカルチャによる差を観測した。
`switch -Wildcard`・`switch -Regex`、`Select-String`、`Group-Object`、`[regex]`の`IgnoreCase`単独でも同じ差を観測した。

# PowerShellの仕様と例

Windows PowerShell 5.1はBOMのないファイルをANSIコードページで読む。
PowerShell 7.7では`.ToUpper()`・`.ToLower()`、`-like`・`-match`・`-replace`・`-split`でカルチャによる差を観測した。
`switch -Wildcard`・`switch -Regex`、`Select-String`、`Group-Object`、`[regex]`の`IgnoreCase`単独でも同じ差を観測した。
外部コマンドの非0終了は`$ErrorActionPreference = 'Stop'`でも例外にならず、`$LASTEXITCODE`に残る。

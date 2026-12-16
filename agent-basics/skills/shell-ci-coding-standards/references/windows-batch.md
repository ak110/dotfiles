# Windowsバッチ

本書はWindowsで動くスクリプトの方式（PowerShellかバッチか）を選ぶ時と、`.cmd`・`.bat`を書く・直す時に、Windowsバッチに固有の誤りを避けて正しく保守しやすい成果物にするための基準と、その仕様と例を持つ。

まずPowerShellで必要な環境を扱えるかを確かめ、以前のWindowsとの互換が必要かPowerShellを使えない場合にバッチを選ぶ。

Windowsのスクリプトを書く担当は、まずPowerShellで必要な環境を扱えるかを確かめる。
以前のWindowsとの互換が必要な場合や、PowerShellを使えない環境でcmd.exeのバッチ（`.cmd`、`.bat`）を選んだら、実行条件と保存形式を以下で確かめる。

## 基本構造

- 遅延環境変数（`setlocal enabledelayedexpansion`）は`!VAR!`が要るブロックだけで有効にする。
- 任意の入力をそのままコマンドとして実行せず、`if`と`goto`で固定の候補へ振り分ける（努力目標）。

## バッチのエンコーディングと改行コード

- ファイルは対象のcmd.exeが使う符号化と既存の保存形式に合わせる。
  日本語のWindowsのACPを前提とする対象ではCP932を使う。
  cmd.exeはシステムのACP（日本語のWindowsではCP932）で解析し、`chcp 65001`はコンソールの入出力のコードページだけを変える。
- 読み書きは`agent-basics:coding-standards/SKILL.md`「書込ツールの改行・BOM保全」に従う。
  CP932を変換するときは`iconv`の文字コード名に`cp932`を指定する。
- `.gitattributes`に`*.cmd text eol=crlf`と`*.bat text eol=crlf`を指定する（格納時はLF、チェックアウト時はCRLF）。
  新規の`.cmd`・`.bat`は作業ツリーでCRLFにする。
  改行は格納側を出す`git show`ではなく作業ツリーで確かめる。

## 仕様と例

cmd.exeはシステムのACP（日本語WindowsではCP932）でバッチを解析する。
`chcp 65001`が変えるのはコンソール入出力のコードページだけである。
`git show`は保存されたバイト列をそのまま出す。

# Windowsバッチ

Windowsスクリプトの方式選定と`.cmd`・`.bat`のエンコーディング・改行破損を防ぐ基準を示す。

- Windowsスクリプトは保守性と安全性の高いPowerShellでの実装可否を先に確かめ、旧Windows互換やPowerShell非対応環境で必要な場面に限ってcmd.exeバッチ（`.cmd`・`.bat`）を選ぶ。

## 基本構造とエンコーディング・改行コード

- `setlocal enabledelayedexpansion`は`!`を含む値の破損を防ぐため`!VAR!`が要るブロックだけに限定し、外部入力は任意コマンド実行を避けて`if`と`goto`で固定候補へ振り分ける。
- cmd.exeはシステムのACP（日本語WindowsではCP932、`chcp 65001`はコンソール入出力のみ変更）でバッチを解析する。
  日本語Windows向けバッチはCP932で保存し、`agent-basics:coding-standards/SKILL.md`「文字の扱い」に沿って`iconv`（`cp932`指定）等で読み書きする。
- `.gitattributes`で`*.cmd text eol=crlf`と`*.bat text eol=crlf`を指定し、作業ツリー上でCRLFになっていることを確かめる（`git show`は格納側のLFを出すため作業ツリーで確認する）。

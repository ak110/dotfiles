# 監査記録: ファイル編集

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/coding-standards/SKILL.md：ファイル更新時の編集ツールの前提：2026年12月27日

LinuxのClaude Code 2.1.358で、ローカルの模擬APIからツール呼び出しを返した。
`claude-opus-5-6`と`claude-opus-4-6`の両方で、単独の`cat`で内容を表示した後の`Edit`と`Write`は成功した。
`cp`・`sed -i`の直後の未読の`Edit`と、未読の既存ファイルへの`Write`は、前者では成功し、後者では`File has not been read yet.`で拒否された。
再検証では、[公式の既読条件](https://code.claude.com/docs/en/tools-reference#edit-tool-behavior)を確認し、操作ごとに別のファイルで同じ手順を試す。

## agent-basics/skills/coding-standards/SKILL.md：文字の扱い：2026年12月27日

LinuxのClaude Code 2.1.358で、BOMとCRLF付きのUTF-8ファイルを`Read`した後、`Edit`は両方を保ち、BOMなし・LFの本文での`Write`はBOMを1つ保ち、改行をLFにした。
再検証では両操作の後のファイルをバイト列で読み、先頭と改行を比べる。

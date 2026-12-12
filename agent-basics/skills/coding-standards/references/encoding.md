# 文字の扱いの仕様と例

## 書込ツールの改行・BOM保全

Claude Codeの`Read`、`Edit`、`Write`はUTF-8を前提にする。
`Edit`は既存ファイルのCRLFとUTF-8のBOMを保ち、`Write`はLF・BOMなしで書く。
`.gitattributes`の`eol=crlf`が管理するのは改行だけである。

# 文字の扱いの仕様と例

## 書込ツールの改行・BOM保全

Claude Codeの`Read`、`Edit`、`Write`はUTF-8を前提にする。
`Edit`は既存ファイルのCRLFとUTF-8のBOMを保ち、`Write`はLF・BOMなしで書く。
`.gitattributes`の`eol=crlf`が管理するのは改行だけである。

## ZIPファイル名の仕様

General Purpose Bit FlagのBit 11はUTF-8を示し、0のときの仕様はCP437。
Windows上の`zipfile.ZipInfo.filename`はバックスラッシュをスラッシュに変えうる。
CP932には2バイト目が`0x5C`の文字（「ソ」「ポ」「表」など）がある。

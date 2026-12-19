# 文字の扱いの仕様と例

書込ツールによる改行コードやBOMの意図しない消失を防ぐ仕様を示す。

## 書込ツールの改行・BOM保全

Claude Codeの`Read`・`Edit`・`Write`はUTF-8を前提とし、`Edit`は既存のCRLFとUTF-8 BOMを保つ一方、`Write`は常にLF・BOMなしで出力する。
`.gitattributes`の`eol=crlf`は改行コードだけを管理しBOMは復元しない。

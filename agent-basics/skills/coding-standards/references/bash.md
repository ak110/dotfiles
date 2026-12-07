# Bashの仕様と例

後段の`grep -q`・`grep -m`・`head`が入力を打ち切るパイプは、`pipefail`下で前段のSIGPIPEにより非0になりうる。
shellcheckの規則名は未引用展開が`SC2086`・`SC2046`、未限定の削除が`SC2115`。

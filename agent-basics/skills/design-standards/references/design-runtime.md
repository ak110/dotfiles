# 実行時の設計の事例

例えば`grub-probe`と`grub-install`は`mdadm`とパーティション情報を参照するため、先に`mdadm`を消すかパーティションを縮めるとGRUBの更新が失敗する。

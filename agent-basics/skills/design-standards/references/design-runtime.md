# 実行時の設計の事例

後続工程が参照する前提を先に壊す順序ミスを防ぐ事例を示す（`agent-basics:design-standards/references/runtime-services.md`「状態を変える多段手順の工程順」）。

- `grub-probe`と`grub-install`は`mdadm`とパーティション情報を実行時に参照するため、先に`mdadm`を削除するかパーティションを縮小するとGRUB更新が失敗する。

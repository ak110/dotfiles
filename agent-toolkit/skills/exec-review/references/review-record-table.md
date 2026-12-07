# 指摘管理表のファイル名

短縮OIDは `git rev-parse --short=7 <revision>` が返す7文字以上の一意な値。
`$CLAUDE_CONFIG_DIR` の既定は `~/.claude`。

## レビュー指摘管理表のパス

| レビュー基準 | 初回の保存先 |
| --- | --- |
| 計画を含む | 一覧と同じディレクトリの `<一覧のstem>.exec-review.tsv`。複数ある場合は作成順で最初の一覧のstem |
| 計画なしのCI記録（WIとの併用を含む） | `$CLAUDE_CONFIG_DIR/plans/ci-<修正系列の開始HEADの短縮OID>.exec-review.tsv` |
| WIのみ | `$CLAUDE_CONFIG_DIR/plans/wi-<処理開始HEADの短縮OID>-<先頭WIのstem>.exec-review.tsv` |

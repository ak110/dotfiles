# 設定キーとWIのfrontmatterの例

| 対象 | 設けない例 | 必要な例 |
| --- | --- | --- |
| 設定キー | 既存の`agents_concurrency`と異なる選択を生まない別名を足す。 | `agents_concurrency`はユーザーが端末の処理能力に合わせて同時起動数を変える。 |
| WIのfrontmatter | `priority`から読める緊急かどうかを別の真偽値として保存する。 | `cooldown_until`は再起動後も着手を待つ期限を読むために保存する。 |

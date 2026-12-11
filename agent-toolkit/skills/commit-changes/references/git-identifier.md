# Git識別子の例と仕様

## 読み手ごとの識別子

| 使う人・場面 | 渡すもの |
| --- | --- |
| 人が変更を見分ける報告・記録・成果物 | 日付と件名、ブランチ・タグ、PR・MR番号、ログURL、計画・WI名、レーン識別子など。commitを示すときはwriting-standardsの文章の基準に従う |
| エージェントがcommitを再取得する記録・工程間の受け渡し | `git rev-parse --short=7 <revision>`による7文字以上の一意な短縮OID。完全なOIDは次節で操作時に解決する |

`--short`だけだと最小長が`core.abbrev`に依存する。
複数revisionを`git rev-parse --short=7`へ渡すと`fatal: Needed a single revision`になる。
PowerShellのpeel式の例は`git rev-parse --verify 'HEAD^{commit}'`である。
`git push`のrefspecの送信元が空になると、リモート参照の削除になる。

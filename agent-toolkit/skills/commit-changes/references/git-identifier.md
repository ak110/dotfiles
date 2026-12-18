# Git識別子の例と仕様

## 読み手ごとの識別子

| 使う人・場面 | 渡すもの |
| --- | --- |
| 人が変更を見分ける報告・記録・成果物 | 日付と件名、ブランチ・タグ、PR・MR番号、ログURL、計画・WI名、レーン識別子（`agent-basics:writing-standards/SKILL.md`準拠） |
| エージェントがcommitを再取得する記録・工程間の受け渡し | `git rev-parse --short=7 <revision>`による7文字以上の一意な短縮OID（完全OIDは操作直前に解決） |

- `--short`単独は`core.abbrev`依存になり、複数revision渡しは`fatal: Needed a single revision`になる。
- PowerShellのpeel式は`git rev-parse --verify 'HEAD^{commit}'`のように引用し、`git push`の空送信元refspecはリモート参照削除になるため必ず非空を確認する。

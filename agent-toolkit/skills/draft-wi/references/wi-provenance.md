# WIの由来と承認・逐語引用

ユーザーが求めた要件とエージェントが補った技術判断を区別し、無断の範囲縮小と手段の過剰固定を防ぐ基準を示す。

## 由来と承認

- **人間由来とエージェント由来の分離**: ユーザー発話・逐語引用・`## ユーザーコメント`・UWI回答で裏付けられる範囲だけを人間由来とし、起草者が補った手段や前提と混同しない。
- **`source`と`scope`**: `source`には起動中の作業またはスキル名（振り返りは`session-review`、`atk run-skill`のUWIは`run-skill`、その他は`agent`）を入れ、`atk run-skill`から保存するUWIの`--scope`は次の対応表に従う。

| スキル | モード | `--scope` |
| --- | --- | --- |
| `agent-toolkit:review-session` | なし | `agent-toolkit:review-session` |
| `agent-toolkit:review-session` | `batch` | `agent-toolkit:review-session batch` |
| `agent-toolkit:process-wi` | なし | `agent-toolkit:process-wi` |
| `agent-toolkit:process-wi` | `single-lane` | `agent-toolkit:process-wi single-lane` |
| `agent-toolkit:process-wi` | `all-repos` | `agent-toolkit:process-wi all-repos` |

### 承認

要求を縮小・不採用にするときや別WIへ分けるときは、`agent-toolkit:manage-wi/SKILL.md`「主な手順」の「終了と統合引き継ぎ」に従う。

- **ユーザー専用の記入欄と逐語引用**: AWIの`## ユーザーコメント`とUWIのユーザー投稿は直接書き換えず（整理は`process-user-comments`を使用）、人間起点AWIの`## ユーザー発言の逐語引用`には実際に届いたユーザー原文だけを転記する。

## 出所と観測の取得

発話や観測の出所（`<record>:<line>`）を確かめる時は、保存済み出力または`session-review-evidence`（メインは自セッション、委譲先は`--delegation-record root`または`parent`）で実記録を照会し、推測で出所を書かない。

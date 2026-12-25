# エージェント向け文書の置き場所と配送

agent-toolkitの文書をロード時機に合わせて3層へ配置し、ホスト差やセッションの圧縮があっても判断に必要な規範を届ける仕様を示す（作成基準は`agent-basics:agent-document-standards`）。

## 置き場所と配送

| 内容 | 置き場所 | 読む契機 |
| --- | --- | --- |
| 品質原則、硬い制約、ユーザー方針、用語、手段の選び方 | `agent-toolkit:atk-mode/SKILL.md`（毎回読むので、全場面で使うものだけを置く） | 作業前とセッションの圧縮後 |
| 作業場面ごとの目的・主な手順・注意点 | `<スキル名>/SKILL.md`（内部スキルは`user-invocable: false`） | 起動条件成立時 |
| 特定ホスト・分岐・書式例など条件付き仕様 | `<スキル名>/references/*.md` | `SKILL.md`の読込条件成立時 |
| 委譲先の共通制約と役割別契約 | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:delegate/roles/<役割名>.{parent,subagent}.md` | 委譲起動時 |

### 最初に読む規範を届ける方法

- Claude Code・Codex・AntigravityのメインはSessionStart hookと圧縮後通知、OpenCodeは`instructions`設定が`agent-toolkit:atk-mode`の読込を案内する。
- `agents_server`委譲先は起動の本文で`agent-toolkit:delegate/references/subagent.md`と`<役割名>.subagent.md`を受け取り、ホスト組み込み委譲先は依頼文の絶対パス指定で読む。

### 配送範囲表

実装は`agent_toolkit/_hooks/rules_context.py`・`agent_toolkit/_agents_server/`・`scripts/sync_codex_agents.py`にある。

| 文書 | メイン（Claude / Codex） | `agents_server`の`delegate` | `agents_server`の軽量mode（`explore`・`write`・`shell`） | ホスト組み込み委譲先 |
| --- | --- | --- | --- | --- |
| agent-toolkitのスキル | 届く | 届く | Claude・Codex `explore`は届かない（Codex `write`・`shell`とAntigravityは届く） | 未確認 |
| `agent-toolkit:delegate/references/subagent.md`と役割文書 | 届かない | 起動の本文で届く | 起動の本文で必要節が届く | 依頼文の指示で読む |
| 個人規範（`~/.claude/rules/`等） | 届く（Codexは`*.local.md`読込指示） | 初期指示で届く | 初期指示で届く | 組み込み`Explore`・`Plan`を除き届く |
| 作業ツリーの`AGENTS.md`等 | 届く | 届く | Claude・Codexは届かない（Antigravityは届く） | 組み込み`Explore`・`Plan`を除き届く |

`~/.claude/CLAUDE.md`はCodexへは`agent-toolkit:host-codex/SKILL.md`「Claude Code向けに配置された規範の読込」経由で届く。

## コンテキスト境界

独立コンテキストで起動した委譲先には委譲元のセッションの履歴・既読ファイル・起動済みスキルが引き継がれないため、必要な入力は起動の本文・依頼文で明示的に渡す。
観測の記録は`docs/development/audit-records-delegation.md`にある（「.claude/skills/agent-toolkit-edit/references/agent-documents.md：コンテキスト境界：2026年9月27日」）。

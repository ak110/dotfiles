# エージェント向け文書の置き場所と配送

agent-toolkitの文書をロード時機に合わせて3層へ配置し、ホスト差やセッションの圧縮があっても判断に必要な規範を届ける仕様を示す（作成基準は`agent-basics:agent-document-standards`）。

## 置き場所と配送

| 内容 | 置き場所 | 読む契機 |
| --- | --- | --- |
| 2つの原則とその注意、手段の選び方、用語 | `agent-toolkit:atk-mode/SKILL.md`（毎回読むので、全場面で使うものだけを置く） | 作業前とセッションの圧縮後 |
| 作業場面ごとの目的・主な手順・注意点 | `<スキル名>/SKILL.md`（内部スキルは`user-invocable: false`） | 起動条件成立時 |
| 特定ホスト・分岐・書式例など条件付き仕様 | `<スキル名>/references/*.md` | `SKILL.md`の読込条件成立時 |
| 委譲先の共通制約と役割別契約 | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:delegate/roles/<役割名>.{parent,subagent}.md` | 委譲起動時 |

### 最初に読む規範を届ける方法

- Claude Code・Codex・AntigravityのメインはSessionStartフックと圧縮後通知、OpenCodeは`instructions`設定が`agent-toolkit:atk-mode`の読込を案内する。
- `agents_server`委譲先は起動の本文で`agent-toolkit:delegate/references/subagent.md`と`<役割名>.subagent.md`を受け取り、ホスト組み込み委譲先は依頼文の絶対パス指定で読む。

### 配送範囲表

実装は`agent_toolkit/_hooks/rules_context.py`・`agent_toolkit/_agents_server/`・`pytools/_internal/connect_personal_norms.py`にある。

| 文書 | メイン（Claude / Codex） | `agents_server`の`delegate` | `agents_server`の軽量mode（`explore`・`write`・`shell`） | ホスト組み込み委譲先 |
| --- | --- | --- | --- | --- |
| agent-toolkitのスキル | 届く | 届く | Claude・Codex `explore`は届かない（Codex `write`・`shell`とAntigravityは届く） | 未確認 |
| `agent-toolkit:delegate/references/subagent.md`と役割文書 | 届かない | 起動の本文で届く | 起動の本文で必要節が届く | 依頼文の指示で読む |
| 個人の規範（`~/.agents/rules/`配下） | 届く | 各CLIの設定で届く | 各CLIの設定で届く | 組み込み`Explore`・`Plan`を除き届く |
| `~/.claude/rules/`に直接置いた規範 | Claudeだけに届く（Codexは`*.local.md`読込指示） | 初期指示で届く | 初期指示で届く | 組み込み`Explore`・`Plan`を除き届く |
| 作業ツリーの`AGENTS.md`等 | 届く | 届く | Claude・Codexは届かない（Antigravityは届く） | 組み込み`Explore`・`Plan`を除き届く |

上の表に加えて、担当の種類ごとに起動時に届く手順書は次のとおりである。
両方の表にない規範は、担当が自分で開いた時だけ届く。
レーン担当は、一覧の説明を見てスキルを開くことがほぼない（2026-12-24〜25のcirceの37会話で、ツールの呼び出し3,125回のうち`Skill`は5回）。
開かせたいスキルは、担当が起動時に受け取る手順書に、開く時とともに名指しする。
レーンと実装の担当は`agent-toolkit:process-wi/references/lane.md`冒頭の表、実行レビューは`agent-toolkit:exec-review/references/reviewer.md`の手順2に置く。

| 担当 | 起動時に届く規範 | 注意 |
| --- | --- | --- |
| レーン担当（`exec`） | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:process-wi/references/lane.md` | 2つの原則とその注意は、`agent-toolkit:process-wi/references/lane.md`冒頭に抜き出した決まりだけが届く |
| 実装担当・レビュー修正担当・CI修正担当（`exec`） | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:delegate/references/exec-worker.md` | `agent-toolkit:process-wi/references/lane.md`は、`agent-toolkit:delegate/references/exec-worker.md`の読込表の指示で自分で開く |
| 自由本文の委譲 | `agent-toolkit:delegate/references/subagent.md` | 品質基準は、依頼文が名指しした分だけが届く |
| オーケストレーター（スーパーバイザーが起動） | `agent-toolkit:process-loop/SKILL.md`と起動の案内 | `atk-mode`は案内に名前が出るだけで、開かれないことが多い |
| ユーザーの発話への返事の担当（`user-reply`） | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:manage-wi/references/records.md`、`agent-toolkit:delegate/references/neutral-investigation.md`、`agent-toolkit:intake-request/SKILL.md` | `bugfix`・`draft-wi`・`confirm-with-user`は、役割文書の手順が開く時とともに名指しする |
| マージキュー担当（スーパーバイザーが起動） | `agent-toolkit:delegate/references/subagent.md`と、手順書の所在を示す起動の本文 | 手順は、`[tool.agent-toolkit.merge-queue]`の`guide`が指す文書に置く（dotfilesは`.claude/skills/develop-dotfiles/references/merge-queue.md`） |
| 実行レビュー（`exec-review`） | `agent-toolkit:delegate/references/subagent.md`、`agent-toolkit:exec-review/references/reviewer.md` | 確かめさせたい条文は`agent-toolkit:exec-review/references/reviewer.md`の手順4に置く |

`~/.claude/CLAUDE.md`は、Codexのメインと組み込みの委譲先へは`agent-toolkit:host-codex/SKILL.md`「Claude Code向けに配置された規範の読込」経由で届く。
`agents_server`が`delegate`で起動したCodexの担当へは起動の通知が示すパスで届く（軽量modeには届かない）。

## コンテキスト境界

独立コンテキストで起動した委譲先には委譲元のセッションの履歴・既読ファイル・起動済みスキルが引き継がれないため、必要な入力は起動の本文・依頼文で明示的に渡す。
全履歴を渡す場合との違いは`docs/development/audit-records-delegation.md`「agent-toolkit/skills/delegate/SKILL.md：会話を引き継ぐ委譲：2026年9月27日」にある。

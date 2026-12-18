# エージェント向け文書の置き場所と配送

agent-toolkitの文書をコンテキストへのロード時機に合わせて配置し、ホスト差や会話圧縮があっても判断に必要な規範を確実に届ける仕様を示す（作成基準は`agent-basics:agent-document-standards`）。

## 置き場所と配送

ロード時機と責務に応じた配置先を次に示す（パスは`agent-toolkit/skills/`基準）。

| 内容 | 置き場所 | 読む契機 |
| --- | --- | --- |
| 全判断に共通する品質原則、硬い制約、ユーザー方針、用語集、場面とスキルの地図 | `agent-toolkit:atk-mode/SKILL.md`（圧縮後に再添付される19,000字以内の常時層） | 作業前と会話圧縮後に起動し、常時コンテキストに保持する |
| 1つの作業場面の完結した判断基準と手順 | `<スキル名>/SKILL.md`（内部スキルは`user-invocable: false`の起動時層） | `description`の起動条件が成立した時 |
| 特定の言語・ホスト・分岐・書式例など条件付きの詳細仕様 | `<スキル名>/references/*.md`（条件付き遅延ロード層） | `SKILL.md`が示した読込時機と条件が成立した時 |
| ホスト固有の操作仕様 | `agent-toolkit:host-claude-code`、`agent-toolkit:host-codex`（差の一覧は`agent-toolkit:run-commands`） | 該当ホストで操作する時 |
| 委譲先の共通制約と返却契約 | `agent-toolkit:delegate/references/subagent.md` | 委譲先の起動本文として配送される |
| 役割別の委譲元起動契約と委譲先作業契約 | `agent-toolkit:delegate/roles/<役割名>.parent.md`、`agent-toolkit:delegate/roles/<役割名>.subagent.md` | 前者は起動前に委譲元が読み、後者は委譲先の起動本文として届く |
| 実装者専用の内部設計記録 | リポジトリの`docs/development/` | プラグインとしては配布しない |

### 入口を届ける経路

ホストの自動読込や圧縮後の保持だけに頼ると規範欠落が生じるため、次の明示手段で届ける。

- Claude Code・Codex・Antigravityのメイン: SessionStart hookが`agent-toolkit:atk-mode`の起動案内を出し、圧縮後通知が再読込を案内する。
- OpenCodeのメイン: 設定の`instructions`登録ファイルがplugin rootの読み替えと作業前・圧縮後の`agent-toolkit-atk-mode`読込を案内する。
- `agents_server`の委譲先（全mode・全ホスト）: 起動本文に`agent-toolkit:delegate/references/subagent.md`の該当節と`<役割名>.subagent.md`を挿入する。
- ホスト組み込み委譲（Claude Codeの`Agent`ツール、Codexの`spawn_agent`）: 自動配送されないため委譲元が依頼文へ絶対パスを記載して読ませる（Claude Codeは`SubagentStart` hookも案内を返す）。
- `atk run-skill`: 起動入力本文に担当作業と引数を記載する。

### 配送範囲表

各起動区分へ届く文書の範囲を実装に基づいて示す。
主な実装は`agent_toolkit/_hooks/rules_context.py`・`agent_toolkit/_agents_server/`・`scripts/sync_codex_agents.py`にある。
配布側は`pytools/_internal/antigravity_plugin.py`と`pytools/_internal/install_opencode_toolkit.py`にある。

| 文書 | Claude Codeのメイン | Codexのメイン | `agents_server`の`delegate` | `agents_server`の`explore`・`write`・`shell` | `Agent`ツールの委譲先 | Codexの組み込み委譲先 |
| --- | --- | --- | --- | --- | --- | --- |
| agent-toolkitのスキル（`atk-mode`を含む） | 届く | 届く | 届く（OpenCodeはplugin rootの`skills/`から明示読込） | Claudeは届かない（`skills=[]`）。Codexは`write`・`shell`のみ（`explore`は無効）。Antigravityは届く | 未確認 | 未確認 |
| `agent-toolkit:delegate/references/subagent.md`と役割文書 | 届かない | 届かない | 起動の本文 | 起動の本文（通知・硬い制約・作業対象と認可・役割節・返却形式） | 依頼文の指示で読む | 依頼文の指示で読む |
| `~/.claude/rules/`の個人規範 | 届く | `host-codex`の読込指示（直下`*.local.md`のみ） | 各backendの初期指示で届く | 同左 | 親のメモリー階層（組み込み`Explore`・`Plan`除く） | `host-codex`の読込指示（直下`*.local.md`のみ） |
| 作業ディレクトリの`AGENTS.md`等 | 届く | 届く | Claude・Codex・Antigravityは届く（OpenCodeは未確認） | Claude・Codexは届かない（`project_doc_max_bytes=0`）。Antigravityは届く | 届く（組み込み`Explore`・`Plan`除く） | 届く |

- `~/.claude/CLAUDE.md`はClaude各区分へはユーザー設定から届く。
  Codexへは`agent-toolkit:host-codex/SKILL.md`「Claude Code向けに配置された規範の読込」から届く。
- Antigravityは`~/.gemini/GEMINI.md`と作業ディレクトリの`AGENTS.md`も読むが、1ファイル上限超過分の切り詰めと常時適用ルール全体上限超過時の参照切替があるため、末尾の規定に頼る判断では実際に届いたことを確かめ未確認なら未確認として扱う。

## コンテキスト境界

独立コンテキストで起動した委譲先には委譲元の会話履歴・既読ファイル・起動済みスキルが引き継がれない。
必要な入力は起動本文・依頼文・配送範囲表の手段で明示的に渡し、会話履歴を継ぐforkとは区別する。

# エージェント向け文書の置き場所と配送

agent-toolkitの文書の置き場所と配送経路を示す仕様表である。
文書の作り方の基準はagent-document-standardsにある。

## 置き場所と配送

文書の配置と読込の関係を示す（パスはagent-toolkitの `skills/` から）。

| 内容 | 置き場所 | 読む契機 |
| --- | --- | --- |
| すべての判断に当てはまる原則の中身、硬い制約、ユーザーの方針、用語集、場面とスキルの地図 | 入口の`agent-toolkit:atk-mode/SKILL.md`（圧縮の後に付け直される範囲。Claude Codeは約2万文字を超えた部分を省く） | 作業の前と会話の圧縮の後に起動し、以後は常にコンテキストにある |
| 1つの場面の手順（ユーザーへの確認と報告、委譲の起動・待機・受領・復旧、commitなど） | その場面を起動条件とする独立したスキルの`<スキル名>/SKILL.md` | descriptionの起動条件が成立した時 |
| 条件付きで使う背景・仕様・対応表・例・測定結果 | そのスキルの`<スキル名>/references/` | 本文が読む時機と理由を示した条件が成立した時 |
| ホストに固有の操作 | host-claude-codeとhost-codex（差の一覧はrun-commandsが持つ） | そのホストで操作する時 |
| 委譲先に共通の制約と返却の決まり（委譲先の入口） | `agent-toolkit:delegate/references/subagent.md` | 委譲先の起動の本文として届く |
| 役割ごとの作業と返却形式、委譲元の起動と検収 | `delegate/roles/<役割名>.subagent.md`、`delegate/roles/<役割名>.parent.md` | 前者は起動の本文として届き、後者は委譲元が起動の前に読む |
| 実装者だけが使う仕組みの内部の仕様 | リポジトリの`docs/development/` | 配布しない |

### 入口を届ける経路

入口は、ホストの自動の起動と圧縮の後の挙動に頼らずに成り立つ経路で届ける。
Claude Codeの`Agent`ツールの委譲先でスキルが使えるかは確かめられておらず、圧縮の前に起動したスキルの本文が圧縮の後のコンテキストになかった観測もあるためである。

- Claude Code、Codex、Antigravityのメイン: SessionStartのhookが入口の起動を求める1行を出し、圧縮の後の通知が入口と進めていた手順書の読み直しを求める。
- OpenCodeのメイン（hookとMCPを登録しない）: 導入時に設定の`instructions`へ登録するファイルが、plugin rootの読み替えと、作業の前と圧縮の後に`agent-toolkit-atk-mode`のスキルを読むことを数行で案内する。
- `agents_server`の委譲先（全modeと全ホスト）: 起動の本文に委譲先の入口の内容と役割文書が入る。
- ホストの組み込み委譲機能の委譲先（`Agent`ツール、Codexの`spawn_agent`）: agent-toolkitの本文は自動では届かない。
  文書の所在の配送経路は委譲元の依頼文である。
  Claude Codeでは`SubagentStart`のhookも委譲先の入口の所在を届ける。
- `atk run-skill`: 起動入力の本文に、起動する作業と引数を書く。

### 配送範囲表

各起動区分のエージェントへどの文書が届くかを示す。
`agents_server`の`task`では役割文書が指定する`mode`の列を読む。
例えば`reader-fit-review`は`explore`、`exec-review`は`delegate`である。
値の出所は実装である。
出所は、hookの`agent_toolkit/_hooks/rules_context.py`と、`agent_toolkit/_agents_server/`の各backendと`launch_prompts.py`である。
ホストごとの生成と導入は`scripts/sync_codex_agents.py`、`pytools/_internal/antigravity_plugin.py`、`pytools/_internal/install_opencode_toolkit.py`が担う。
出所のパスはplugin root（`agent-toolkit/`）、生成・導入のパスはリポジトリルートからの相対パスである。

| 文書 | Claude Codeのメイン | Codexのメイン | `agents_server`の`delegate` | `agents_server`の`explore`・`write`・`shell` | `Agent`ツールの委譲先 | Codexの組み込み委譲先 |
| --- | --- | --- | --- | --- | --- | --- |
| agent-toolkitのスキル（入口を含む） | 届く | 届く | 届く（Antigravityは有効なプラグインから。OpenCodeは自動登録せず、plugin rootの`skills/`から明示的に読む） | Claudeは届かない（`skills=[]`）。Codexは`write`・`shell`だけ（`explore`はプラグイン無効）。Antigravityは届く | 未確認 | 未確認 |
| 委譲先の入口と役割文書 | 届かない | 届かない | 起動の本文 | 起動の本文（`agent-toolkit:delegate/references/subagent.md`の通知、「硬い制約」、「作業対象と認可」、役割の節、「返却形式の受け渡し」） | 依頼文の指示で読む | 依頼文の指示で読む |
| ユーザーが`~/.claude/rules/`に置いた規範 | 届く（ユーザー規範） | host-codexの読み込み指示（直下の`*.local.md`だけ） | Claudeはユーザー設定の読み込み元、Codexはdeveloper指示、Antigravityは起動・再開の指示、OpenCodeは指示の先頭 | 同左 | 親のメモリー階層（組み込みの`Explore`・`Plan`を除く） | host-codexの読み込み指示（直下の`*.local.md`だけ） |
| 作業ディレクトリのプロジェクト規範（`AGENTS.md`など） | 届く | 届く | Claude、Codex、Antigravityは届く。OpenCodeは未確認 | Claudeは届かない。Codexは届かない（`project_doc_max_bytes=0`）。Antigravityは届く。OpenCodeは未確認 | 届く（組み込みの`Explore`・`Plan`を除く） | 届く |

- `~/.claude/rules/myprojects.md`のようにClaude Code向けに配布する規範は、Codexでは`agents_server`の委譲先だけに届く。
- `~/.claude/CLAUDE.md`は、Claudeの各起動区分へはユーザー設定の読み込み元から、Codexのエージェントへはhost-codexの「Claude Code向けに配置された規範の読込」から届く。
- Antigravityのメインと委譲先は、`~/.gemini/GEMINI.md`と作業ディレクトリの`AGENTS.md`も読む。
  読み込み元にファイルを置いたことは、その全文がセッションに届いた証拠ではない（Antigravityの公式のルール資料は大きさの上限を2つ定める。1ファイルの上限を超えた部分は切り詰められ、常時適用のルール全体の上限を超えると大きいルールから参照に切り替わる）。
  末尾の規定に頼る判断では、その規定が届いたことを確かめ、確かめられなければ未確認として扱う。
- プロジェクト規範の自動読み込みの行は実機の観測による。

## コンテキスト境界

独立したコンテキストで起動した委譲先の入力には、委譲元の会話履歴、読み込み済みのファイル、起動済みのスキルは入らない。
`agents_server` の委譲先への配送は、起動本文、依頼文、配送範囲表に示した内容である。
共通の起動本文の原本は `agent-toolkit:delegate/references/subagent.md` で、Claude Code固有の記述の配送先はClaude Codeの委譲先に限られる。
会話履歴を継ぐforkは独立した起動とは別の方式である。

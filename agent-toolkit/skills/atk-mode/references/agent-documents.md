# エージェント向け文書の置き場所と配送

このファイルは、agent-toolkitの規範を誰がいつ使うかに合わせてどこへ置き、各起動区分のエージェントへどう届くかを定める。
agent-toolkitの文書を改める担当は、置き場所と起動時の配送をここで照合し、条件付きの規範が使う判断に入る前に届くことを確かめる。
文書の作り方、スキル、役割文書とサブエージェント定義の基準はagent-document-standardsが持つ。
本書は、それらへagent-toolkitが加える差分（置き場所、配送、スキルの実装、委譲先のコンテキスト）だけを持つ。

## 置き場所と配送

agent-toolkitの規範は、全エージェントへ常に読み込ませるファイル（常時規範）を使わずに、読む主体と読む契機に合わせて次のどこかへ置く（パスはagent-toolkitの`skills/`から）。

| 内容 | 置き場所 | 読む契機 |
| --- | --- | --- |
| 全ての判断に当てはまる原則の中身、硬い制約、ユーザーの方針、用語集、場面とスキルの地図 | 入口の`agent-toolkit:atk-mode/SKILL.md`（圧縮の後に付け直される範囲。Claude Codeは約2万文字で切る） | 作業の前と会話の圧縮の後に起動し、以後は常にコンテキストにある |
| 1つの場面の手順（ユーザーへの確認と報告、委譲の起動・待機・受領・復旧、commitなど） | その場面を起動条件とする独立したスキルの`<スキル名>/SKILL.md` | descriptionの起動条件が成立した時 |
| スキルの中で途中の条件が成立した時だけ使う詳細 | そのスキルの`<スキル名>/references/` | 本文が読む時機と理由を示した条件が成立した時 |
| ホストに固有の操作 | host-claude-codeとhost-codex（差の一覧はrun-commandsが持つ） | そのホストで操作する時 |
| 委譲先に共通の制約と返却の決まり（委譲先の入口） | `agent-toolkit:delegate/references/subagent.md` | 委譲先の起動の本文として届く |
| 役割ごとの作業と返却形式、委譲元の起動と検収 | `delegate/roles/<役割名>.subagent.md`、`delegate/roles/<役割名>.parent.md` | 前者は起動の本文として届き、後者は委譲元が起動の前に読む |
| 実装者だけが使う仕組みの内部の仕様 | リポジトリの`docs/development/` | 配布しない |

- 全エージェントに必要な内容を追加する時は、入口の上限に収まるかを先に確かめ、収まらなければ場面のスキルへ置いて入口の地図から起動条件で届ける。
  全ての作業の読む量が増えるため、常に読み込ませるファイルの新設と、hookの通知への規範の本文の差し込みは避ける。
- 委譲元と委譲先の双方が守る受け渡し（状態行、続行不能の区分、通知、追加報告の行）は委譲先の入口に置き、役割文書には役割に固有の結果欄と差分だけを書く。
- hookの通知、CLIの次の操作、MCPのツールの説明文に書くのは、検出した事実と求める操作だけとする。

### 入口を届ける経路

入口は、ホストの自動の起動と圧縮の後の挙動に頼らずに成り立つ経路で届ける。
Claude Codeの`Agent`ツールの委譲先でスキルが使えるかは確かめられておらず、圧縮の前に起動したスキルの本文が圧縮の後のコンテキストに無かった観測もあるためである。

- Claude Code、Codex、Antigravityのメイン: SessionStartのhookが入口の起動を求める1行を出し、圧縮の後の通知が入口と進めていた手順書の読み直しを求める。
- OpenCodeのメイン（hookとMCPを登録しない）: 導入時に設定の`instructions`へ登録するファイルが、plugin rootの読み替えと、作業の前と圧縮の後に`agent-toolkit-atk-mode`のスキルを読むことを数行で案内する。
- `agents_server`の委譲先（全modeと全ホスト）: 起動の本文に委譲先の入口の内容と役割文書が入る。
- ホストの組み込み委譲機能の委譲先（`Agent`ツール、Codexの`spawn_agent`）: agent-toolkitの本文は自動では届かない。
  委譲元が依頼文で、委譲先の入口（delegateスキルの`agent-toolkit:delegate/references/subagent.md`）と役割文書の絶対パスを示す。
  Claude Codeでは`SubagentStart`のhookも委譲先の入口の所在を届ける。
- 常駐のAWI処理と`atk run-skill`: 起動入力の本文に、起動する作業と引数を書く。

### 配送範囲表

各起動区分のエージェントへどの文書が届くかを示す。
値は実装から取り出しており、表と実装が一致しない時は実装を正として表を直す。
出所は、hookの`agent_toolkit/_hooks/rules_context.py`と、`agent_toolkit/_agents_server/`の各backendと`launch_prompts.py`である。
ホストごとの生成と導入は`scripts/sync_codex_agents.py`、`pytools/_internal/antigravity_plugin.py`、`pytools/_internal/install_opencode_toolkit.py`が担う。
出所のパスはagent-toolkitのplugin root（dotfilesリポジトリの`agent-toolkit/`）から、生成と導入のパスはdotfilesリポジトリのルートから書く。

| 文書 | Claude Codeのメイン | Codexのメイン | `agents_server`の`task`・`delegate` | `agents_server`の`explore`・`write`・`shell` | `Agent`ツールの委譲先 | Codexの組み込み委譲先 |
| --- | --- | --- | --- | --- | --- | --- |
| agent-toolkitのスキル（入口を含む） | 届く | 届く | 届く（Antigravityは有効なプラグインから。OpenCodeは自動登録せず、plugin rootの`skills/`から明示的に読む） | Claudeは届かない（`skills=[]`）。Codexは`write`・`shell`だけ（`explore`はプラグイン無効）。Antigravityは届く | 未確認 | 未確認 |
| 委譲先の入口と役割文書 | 届かない | 届かない | 起動の本文 | 起動の本文（`agent-toolkit:delegate/references/subagent.md`の通知、「硬い制約」、役割の節、「返却形式の受け渡し」） | 依頼文の指示で読む | 依頼文の指示で読む |
| ユーザーが`~/.claude/rules/`に置いた規範 | 届く（ユーザー規範） | host-codexの読み込み指示（直下の`*.local.md`だけ） | Claudeはユーザー設定の読み込み元、Codexはdeveloper指示、Antigravityは起動・再開の指示、OpenCodeは指示の先頭 | 同左 | 親のメモリー階層（組み込みの`Explore`・`Plan`を除く） | host-codexの読み込み指示（直下の`*.local.md`だけ） |
| 作業ディレクトリのプロジェクト規範（`AGENTS.md`など） | 届く | 届く | Claude、Codex、Antigravityは届く。OpenCodeは未確認 | Claudeは届かない。Codexは届かない（`project_doc_max_bytes=0`）。Antigravityは届く。OpenCodeは未確認 | 届く（組み込みの`Explore`・`Plan`を除く） | 届く |

- `~/.claude/rules/myprojects.md`のようにClaude Code向けに配布する規範は、Codexでは`agents_server`の委譲先だけに届く。
- `~/.claude/CLAUDE.md`は、Claudeの各起動区分へはユーザー設定の読み込み元から、Codexのエージェントへはhost-codexの「Claude Code向けに配置された規範の読込」から届く。
- Antigravityのメインと委譲先は、`~/.gemini/GEMINI.md`と作業ディレクトリの`AGENTS.md`も読む。
- OpenCodeの委譲先でプロジェクト規範が必要な時は、必要な本文を依頼文へ含める。
- `atk wi process-loop`が対話CLIで起動する統括はメインの列の配送を受ける。
  統括の複数対象での責務は、process-wiの登録全体のAWI処理の「担当の役割」が定める。
- プロジェクト規範の自動読み込みの行は実機の観測による。

## スキルの実装

agent-toolkitのスキルを書く時の差分である。

### スキル間操作

ユーザーへの完了報告の内容と形式はreport-to-userが定める。
個別のスキルの中では、report-to-userの実行を指示するだけにとどめる。
個別のスキルの側で報告を完結させると工程がそこで終わり、完了報告の手順が実行されなくなるためである。

### ユーザーが起動するスキルの着手手順

着手前に確かめたい事項は、実際に必要になった時点で尋ねるほか、デフォルトの動作を採用して進め、採用した動作を事後の報告で伝えてもよい。
確認を実際に必要になった時点で行う規則は、agent-document-standardsのスキルの基準にある。

## コンテキスト境界

委譲先のコンテキストは委譲元から独立しており、委譲元の会話履歴、読み込み済みのファイル、起動済みのスキルは委譲先の入力の外にある。
下位の担当を起動する場合も同じである。

- `agents_server`の委譲先が受け取るのは、依頼文と、起動の本文（委譲先の入口の内容と役割文書）と、本書「配送範囲表」の各行に限られる。
  委譲先に必要な入力は依頼文に書く。
- 会話履歴を継ぐforkは例外であり、選び方と起動はdelegate、Codexの`fork_turns`の指定はhost-codexに従う。
  役割文書を渡す起動は、会話履歴を継がない独立したコンテキストで行う。
- 会話履歴、プロジェクトの`AGENTS.md`、hookの通知に規範が含まれる場合も、委譲先に共通の決まりは起動の本文で届ける。
  委譲先に共通の決まりの原本は委譲先の入口（`agent-toolkit:delegate/references/subagent.md`）の1つであり、`agents_server`の全modeとCodexとOpenCodeの起動へ同じ原本から届ける。
- Claude Codeに固有の委譲先向けの記述は、Claude Codeの委譲先だけへ届ける。

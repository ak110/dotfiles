# スキルとサブエージェント定義のホスト仕様

スキルの起動主体に応じたfrontmatter設定値と、Claude Codeのパス解決・フォーク実行・サブエージェント定義の登録と配送の仕様を示す。

## YAML frontmatter

| 起動する主体 | 宣言 |
| --- | --- |
| エージェント専用 | `user-invocable: false` |
| ユーザーの手動起動専用（副作用の大きい作業など） | `disable-model-invocation: true`（Claude Code固有） |
| エージェントとユーザーの双方 | どちらも設定しない |

## Claude Codeのパス解決とフォーク

- `${CLAUDE_SKILL_DIR}` は本文の処理時に`SKILL.md`のあるディレクトリの絶対パスへ展開される。
- `context: fork` は独立したエージェントのコンテキストを作り、`agent` はその種別を表す。
- `agent: Explore` と `agent: Plan` は親の`CLAUDE.md`とルールを引き継がない。
- フォークは会話履歴を持たず、終了時に要約を親へ返す。
  既定のバックグラウンド実行で利用できるツールは前景より少ない。
- 入れ子の既定はメインの下に3階層までで、`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` で変わる。
- `agent:` が `agents/` 配下の定義を指すときは、その定義のモデルとツール制限が適用される。

ホストの資料: [フォークの実行](https://code.claude.com/docs/en/skills#run-skills-in-a-subagent)、[入れ子の制限](https://code.claude.com/docs/en/sub-agents#let-subagents-spawn-their-own-subagents)。

## サブエージェント定義の登録と配送

`agents/`は再帰的に走査され、サブディレクトリのファイルも定義として登録される（プラグインでは`<plugin-name>:<サブディレクトリ名>:<name>`として公開される）。

- `~/.claude/agents/`と`.claude/agents/`の定義は編集から数秒で次の委譲に反映される（[公式の定義ファイルの説明](https://code.claude.com/docs/en/sub-agents#write-subagent-files)）。
  プラグインの`agents/`の変更反映には `/reload-plugins` が要り、`--add-dir`・`/add-dir`で追加した定義や`--disable-slash-commands`起動セッションでは再起動が要る。

`Agent`ツールで`agents/`の定義から起動したサブエージェントは次の入力を受け取る。

- 定義の本文と実行環境が付与する環境情報
- 委譲元が組み立てた委譲プロンプト
- 委譲元が読み込んでいるメモリー階層（`CLAUDE.md`やプロジェクトのルールなど）
- 親セッション開始時点のGit状態（Gitリポジトリ外または`includeGitInstructions: false`では付かない）
- `skills`で宣言したスキルの全文
- セッション内で稼働中の他の名前付きエージェントの名簿（`tools`に`SendMessage`があり他エージェントがいる場合）

役割文書は次のように分ける。

| 読む担当 | 文書が持つ内容 |
| --- | --- |
| 委譲元 | 入力の確定、起動、待機、受領、検収、採否、統合 |
| 委譲先 | 入力の宣言、実行の手順、出力の形式。冒頭で担当する責務を示す |

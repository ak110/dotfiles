# スキルの設定値とホストの仕様

スキルの起動主体に応じたfrontmatter設定値と、Claude Codeのパス解決・fork実行の仕様を示す。

## YAML frontmatter

| 起動する主体 | 宣言 |
| --- | --- |
| エージェント専用 | `user-invocable: false` |
| ユーザーの手動起動専用（副作用の大きい作業など） | `disable-model-invocation: true`（Claude Code固有） |
| エージェントとユーザーの双方 | どちらも設定しない |

## 本文と資料の分離例

保存前に検証する条件や失敗後に再開する条件は、起動時に判断へ要るため本文に置く。
検証コマンドの引数一覧や入出力例は資料へ分けられる。
起動時に本文として配送される役割文書と、作業中にパスから読み取る資料は、ファイル名ではなく配送方法で区別する。

## Claude Codeのパス解決とfork

- `${CLAUDE_SKILL_DIR}` は本文の処理時に`SKILL.md`のあるディレクトリの絶対パスへ展開される。
- `context: fork` は独立したエージェントのコンテキストを作り、`agent` はその種別を表す。
- `agent: Explore` と `agent: Plan` は親の`CLAUDE.md`とルールを引き継がない。
- forkは会話履歴を持たず、終了時に要約を親へ返す。
  既定のバックグラウンド実行で利用できるツールは前景より少ない。
- 入れ子の既定はメインの下に3階層までで、`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` で変わる。
- `agent:` が `agents/` 配下の定義を指すときは、その定義のモデルとツール制限が適用される。

ホストの資料: [forkの実行](https://code.claude.com/docs/en/skills#run-skills-in-a-subagent)、[入れ子の制限](https://code.claude.com/docs/en/sub-agents#let-subagents-spawn-their-own-subagents)。

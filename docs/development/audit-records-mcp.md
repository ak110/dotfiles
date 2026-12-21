# 監査記録: MCPサーバー

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/design-standards/references/mcp-server-design.md：MCPサーバーの設計指針の仕様資料：2026年10月2日

2026年10月2日、同書の典拠表の各資料を取得した。
Claude Code公式資料（Claude Code 2.1.286の時点）の「For MCP server authors」は、ツール説明とserver instructionsを各2,048文字に切り詰めると記す。
この値は`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`で変更できる。
「MCP output limits and warnings」は1万トークンの警告と2万5千トークンの上限を記し、上限を変える`MAX_MCP_OUTPUT_TOKENS`と`_meta["anthropic/maxResultSizeChars"]`を示す。
MCP 2025-11-25のSchema Referenceは`InitializeResult.instructions`をsystem promptへ加えてもよいヒントとし、`ToolAnnotations`の全項目をヒントとする。
再検証は各資料の該当節を取得し、切り詰めの文字数、出力上限、instructionsの扱いを比べる。
値が変わった場合は`agent-basics/skills/design-standards/references/runtime-services.md`「設計の推奨とホスト固有の条件」と、`_agents_server/tool_descriptions_test.py`の説明長のテストを改める。

同書の観点をagents_server（MCP Python SDK 1.30.0）へ適用した判定は「適用済み」「任意の改善候補」「仕様上の是正」に分け、任意の推奨との相違だけでは不良と判定しなかった。
適用前の`start`の説明は2,932文字で、設定を変えない状態では後半が切り詰められていたため是正した。

## agent-basics/skills/design-standards/references/runtime-services.md：設計の推奨とホスト固有の条件：2026年10月13日

2026年10月13日、Claude Codeの公式リリースノートを`gh release view <タグ> -R anthropics/claude-code`で取得した。
2つのバージョンの変更項目は次のとおりである。

```text
v2.1.295: Changed MCP tool descriptions the model loads through tool search to be cut at 16,384 characters instead of 2,048
v2.1.296: Changed the default limit on MCP tool descriptions sent up front and on MCP server instructions from 2,048 to 4,096 characters
```

取得元は[v2.1.295](https://github.com/anthropics/claude-code/releases/tag/v2.1.295)と[v2.1.296](https://github.com/anthropics/claude-code/releases/tag/v2.1.296)である。
2026年10月11日の時点の公式MCPガイドには2,048文字の記述が残っていたため、バージョンを特定したリリースノートを根拠とする。
上限を変える`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`は2026年10月2日の公式資料の記述であり、後のバージョンでの名称は再確認していない。
引数の説明への適用は両リリースノートとも記していない。
初期送信の4,096文字と検索後の16,384文字を同時に満たすため、agents_serverは検索の有無で説明を変えない。

再検証は同じコマンドで後続のバージョンのリリースノートからMCPの説明とinstructionsの上限の変更項目を探し、公式MCPガイドの「For MCP server authors」と比べる。
値が変わった場合は同書の「ホスト固有の条件」、`tool_descriptions.py`の`START_DESCRIPTION`直前のコメントと説明長のテストを改める。

## agent-basics/skills/design-standards/references/mcp-server-design.md：MCPサーバーの設計指針の仕様資料：2026年10月29日

2026年10月29日、公式マーケットプレイス`anthropics/claude-plugins-official`の複製`~/.claude/plugins/marketplaces/claude-plugins-official/`から`mcp-server-dev`の資料を読んだ。
複製のコミットは、同ディレクトリの`.gcs-sha`が`f8c5e7a1dcb71b10cb74586224b5401f3de5db28`、`~/.claude/plugins/known_marketplaces.json`の`lastUpdated`が`2026-10-29T07:27:00.345Z`である。
`build-mcp-server/references/tool-design.md`の「Tool annotations」は、`readOnlyHint`・`destructiveHint`・`idempotentHint`・`openWorldHint`の意味とホストの扱いを表で示す。
同節は、全読取ツールへ`readOnlyHint: true`を付けるよう勧める。
同書冒頭の「Anthropic Directory hard requirements」は、Directoryへ提出するサーバーの合否条件として、全ツールの`readOnlyHint`・`destructiveHint`・`title`、読み書きのツール分割、説明文での行動指示の禁止などを挙げる。
`server-capabilities.md`は`instructions`、sampling、roots、logging、progress、cancellation、completionを扱う。

再検証は同じ複製かGitHubの同じパスから各資料を取得し、注釈の推奨とDirectoryの条件を同書の「ツール注釈」と典拠表の注記と比べる。
推奨が変わった場合は同書を改める。

## agent-basics/skills/design-standards/references/runtime-services.md：設計の推奨とホスト固有の条件：2026年10月29日

2026年10月29日、Claude Code 2.1.312の本体（`~/.local/share/claude/versions/2.1.312`）を`rg -a -o`で検索した。
MCPツールの呼び出しで`mayHaveRun`を持つ接続断の例外が起きた場合、本体は実行前の失敗か、ツールの`readOnlyHint===!0`のときに再試行する分岐を持つ。
別の再試行経路は、実行前の失敗、`isConcurrencySafe`、`annotations?.idempotentHint===!0`のいずれかで再試行する。
MCPツールの`isConcurrencySafe`は`annotations?.readOnlyHint??!1`を返すため、`readOnlyHint: true`のツールは並行呼び出しの対象にもなる。
権限の自動許可への注釈の作用は確認していない。

再検証は後続のバージョンの本体を`develop-dotfiles`「ホスト本体のバイナリの検索」の手順で`mayHaveRun`と`isConcurrencySafe(){return`を検索し、再試行と並行実行の条件を比べる。
条件が変わった場合は同書の「ホスト固有の条件」を改める。

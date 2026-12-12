# hookの資料・入出力仕様

## 公式リファレンス（Claude Code）

一次資料は、公式マーケットプレイス（`anthropics/claude-plugins-official`）の`skill-creator:skill-creator`と`plugin-dev`のスキル、Claude Codeの公式ドキュメント、Codexの<https://learn.chatgpt.com/docs/hooks>である。
両プラグインは有効化しなくても`~/.claude/plugins/marketplaces/claude-plugins-official/plugins/<プラグイン名>/`から読め、そこにない仕様と手元の認識と違う点は公式ドキュメントで確かめる。
公式ドキュメントは`https://code.claude.com/docs/ja/`の各ページ（hooksやskillsの頁など）で、他のページは索引`https://code.claude.com/docs/llms.txt`の英語版URLの`/en/`を`/ja/`に替えて読む。

## モデル別の公式プロンプトガイド

- Claude: [Prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)と、同サイトのモデル別ガイド（[Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)、[Sonnet 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)、[Haiku 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)、[Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)など。effort、完遂の指示、承認規則、委譲を扱う）がある。
- OpenAI: [Prompt engineering](https://platform.openai.com/docs/guides/prompt-engineering)はモデル別ガイドと推論設定の索引。
  [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)はモデルのAPI仕様、[Using GPT-6.2](https://developers.openai.com/api/docs/guides/latest-model#prompting-best-practices)はGPT-6.2ファミリーの共通の出発点である。
  [GPT-6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol)が案内する[Using GPT-6](https://developers.openai.com/api/docs/guides/latest-model#gpt-61-sol)はGPT-6 Astraでの観測に基づく。

## matcher設定

ツール名で`matcher`を評価するイベントは、`PreToolUse`、`PostToolUse`、`PostToolUseFailure`、`PermissionRequest`、`PermissionDenied`の5つである。
`"*"`、空文字列、キーの省略はすべてのツールに一致する。
英数字と`_`、`-`、空白、`,`、`|`だけの文字列は`|`か`,`で区切ったツール名の完全一致として評価する。
それ以外の文字を含む文字列は、先頭と末尾を固定しないJavaScriptの正規表現として評価する（公式の`Matcher patterns`節）。

## Codexの編集ツール入力

Codexの`apply_patch`はmatcherでは`Edit`・`Write`の別名として一致するが、入力の`tool_name`は`apply_patch`のままである。
変更内容は`tool_input.command`に`*** Begin Patch`から`*** End Patch`までの構文で渡り、1回の呼び出しに複数ファイルの`Add File`、`Update File`、`Delete File`、`Move to`と`@@`区切りの差分が入る。

## 出力フィールドの使い分け

| フィールド | 表示先 | 用途 |
| --- | --- | --- |
| `hookSpecificOutput.additionalContext` | エージェント | `PreToolUse`・`PostToolUse`・`UserPromptSubmit`では継続を強制せず、`Stop`・`SubagentStop`では強制する |
| `hookSpecificOutput.updatedToolOutput` | エージェント | `PostToolUse`でモデルへ渡すツール結果の置き換え。同じイベントの複数のhookは元の出力に対して並行に動き、最後に返った置き換えが採られる |
| `reason` | エージェント（`decision: "block"`のときだけ） | 遮断の理由 |
| `permissionDecisionReason` | denyではエージェント、allow・askではユーザーだけ | `PreToolUse`の決定の理由 |
| `systemMessage`・`stopReason` | ユーザーだけ | 情報の通知、是正を求める通知のコピー、`continue: false`のときの終了メッセージ |
| `decision.*` | `PermissionRequest`専用 | 許可・拒否の決定。`hookSpecificOutput`の直下に置く |

公式の[JSON output](https://code.claude.com/docs/en/hooks#json-output)は、`additionalContext`、`systemMessage`、`initialUserMessage`の各文字列と通常の標準出力に10,000文字の上限を定める。
JSONでは欄の値ごと、通常の標準出力では全体で数え、同じイベントの複数のhookも個別に数える。
超えた全文はセッション内の一時ファイルへ保存されてパスと先頭最大2,000文字のプレビューに置き換わり、モデルへ読取は促されないため。
`PreToolUse`が終了コード2で返す標準エラー出力はこの上限の対象外。
ターン中や`/compact`後のhookが遮断・失敗した際の長いログは別で、Claude Code 2.1.332から短縮される。
通常の出力上限の変更ではない。

## UserPromptSubmit

エージェントがそのターンの応答を作る前に、`hookSpecificOutput.additionalContext`でユーザー発話の前にコンテキストを差し込む。
Claude Codeでは`decision`と独立に差し込め、標準出力へ書いたテキストもコンテキストに加わる。

## Stop/SubagentStopの入力

`Stop`と`SubagentStop`の共通入力は`session_id`、`prompt_id`、`transcript_path`、`cwd`、`permission_mode`、`effort`、`hook_event_name`である。
両イベントとも`stop_hook_active`、`last_assistant_message`、`background_tasks`、`session_crons`も受け取る。
`SubagentStop`は`agent_id`、`agent_type`、`agent_transcript_path`も受け取り、その`background_tasks`と`session_crons`は親セッション全体の範囲を表す。
Claude Code 2.1.331の変更で最終応答の記録を待つようになったのはDesktopの`Stop`と`SubagentStop`である。
`background_tasks`の各要素は`id`、`type`、`status`、`description`を持ち、`type`はタスクを作った機能（`shell`、`subagent`、`monitor`、`workflow`、`teammate`、`cloud session`、`MCP task`）を表す。

## auto modeのルール区分

- `allow`: 明示的に許可する操作
- `soft_deny`: 標準では拒否し、ユーザーの要求や文脈に応じて許可（`clears`）する操作
- `hard_deny`: どの状況でも拒否する操作
- `environment`: 信頼境界（対象のリポジトリ、ドメイン、バケット、クラウドサービスなど）の定義

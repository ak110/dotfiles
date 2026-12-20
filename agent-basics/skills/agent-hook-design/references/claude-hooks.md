# hookの資料・入出力仕様

Claude CodeとCodexにおけるhookの一次資料、matcherの評価規則、出力フィールドと上限、イベント入力の仕様を示す。

## 公式リファレンス（Claude Code）

一次資料は公式マーケットプレイス（`anthropics/claude-plugins-official`）の`skill-creator`と`plugin-dev`である。
合わせてClaude Code公式ドキュメント（`https://code.claude.com/docs/ja/`、`https://code.claude.com/docs/llms.txt`）とCodexの<https://learn.chatgpt.com/docs/hooks>を使う。
公式マーケットプレイスのプラグインは有効化前でも`~/.claude/plugins/marketplaces/claude-plugins-official/plugins/<プラグイン名>/`から読め、不足や差異は公式ドキュメントで確かめる。

## モデル別の公式プロンプトガイド

- Claude: [Prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)およびモデル別ガイド（[Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)、[Sonnet 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)、[Haiku 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)、[Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)など）。
- OpenAI: [Prompt engineering](https://platform.openai.com/docs/guides/prompt-engineering)および[最新モデルのガイド](https://developers.openai.com/api/docs/guides/latest-model#prompting-best-practices)（冒頭で対象モデルを確かめて読む）。

## matcher設定

ツール名で`matcher`を評価するイベントは`PreToolUse`、`PostToolUse`、`PostToolUseFailure`、`PermissionRequest`、`PermissionDenied`の5つである。
`"*"`・空文字列・省略は全ツールに一致し、英数字と`_`・`-`・空白・`,`・`|`のみの文字列は`|`か`,`区切りの完全一致、それ以外の文字を含む文字列は先頭末尾非固定のJavaScript正規表現として評価される。

## Codexの編集ツール入力

Codexの`apply_patch`はmatcherでは`Edit`・`Write`の別名に一致し、入力の`tool_name`は`apply_patch`となる。
変更内容は`tool_input.command`に`*** Begin Patch`から`*** End Patch`の構文で渡り、1回の呼び出しに複数ファイルの追加・更新・削除・移動差分が含まれる。

## 出力フィールドの使い分け

| フィールド | 表示先 | 用途 |
| --- | --- | --- |
| `hookSpecificOutput.additionalContext` | エージェント | `PreToolUse`・`PostToolUse`・`UserPromptSubmit`では継続を強制せず、`Stop`・`SubagentStop`では強制する |
| `hookSpecificOutput.updatedToolOutput` | エージェント | `PostToolUse`でツール結果の置換（複数hook並行時は最後に返った置換を採用） |
| `reason` | エージェント（`decision: "block"`時のみ） | 遮断の理由 |
| `permissionDecisionReason` | denyではエージェント、allow・askではユーザーのみ | `PreToolUse`の決定理由 |
| `systemMessage`・`stopReason` | ユーザーのみ | 情報通知、是正通知のコピー、`continue: false`時の終了メッセージ |
| `decision.*` | `PermissionRequest`専用 | 許可・拒否の決定（`hookSpecificOutput`直下） |

公式の[JSON output](https://code.claude.com/docs/en/hooks#json-output)では、`additionalContext`・`systemMessage`・`initialUserMessage`と通常の標準出力に個別の10,000文字上限がある。
`PreToolUse`終了コード2の標準エラー出力はこの上限の対象外である。
上限超過分は一時ファイルパスと先頭最大2,000文字のプレビューに置き換わり、モデルへ自動読取は促されない（Claude Code 2.1.332以降の遮断・失敗ログ短縮はこれとは別仕様である）。

## UserPromptSubmit

ターンの応答生成前に`hookSpecificOutput.additionalContext`（Claude Codeでは標準出力テキストも可）でユーザー発話の前にコンテキストを差し込む。

## Stop/SubagentStopの入力

共通入力は`session_id`、`prompt_id`、`transcript_path`、`cwd`、`permission_mode`、`effort`、`hook_event_name`などである。
さらに`stop_hook_active`、`last_assistant_message`、`background_tasks`、`session_crons`を含む。
`SubagentStop`は加えて`agent_id`、`agent_type`、`agent_transcript_path`を受け取る。
`background_tasks`と`session_crons`は親セッション全体の範囲を表す（最終応答記録の待機保証はClaude Code 2.1.331以降のDesktopが対象）。

## auto modeのルール区分

- `allow`: 明示的に許可する操作
- `soft_deny`: 標準では拒否し、ユーザーの要求や文脈に応じて許可（`clears`）する操作
- `hard_deny`: どの状況でも拒否する操作
- `environment`: 信頼境界（対象リポジトリ、ドメイン、バケット、クラウドサービスなど）の定義

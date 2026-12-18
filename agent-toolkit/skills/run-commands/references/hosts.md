# ホストごとの差

守る結果: ホスト間の通知・委譲・送達・待機の差を正確に読み替え、環境差による手順不成立を防ぐ。

## 差の一覧

| 項目 | Claude Code | Codex | Antigravity | OpenCode |
| --- | --- | --- | --- | --- |
| `atk-mode`の届き方 | SessionStart通知で`agent-toolkit:atk-mode`を起動 | SessionStart通知で`<plugin root>/skills/atk-mode/SKILL.md`を全文読取（`agent-toolkit:host-codex/SKILL.md`） | SessionStart通知で起動（長文は各スキルのAntigravity用全文資料へ分割配置） | `instructions`案内で`agent-toolkit-atk-mode`を読取 |
| 会話の圧縮の後 | SessionStart（`compact`）通知で再起動（`agent-toolkit:host-claude-code/SKILL.md`） | SessionStart（`compact`）通知で再読取 | 未確認 | `instructions`案内で再読取 |
| `agents_server`委譲先への届き方 | 起動本文（委譲先入口と役割文書） | 同左 | 同左 | 同左 |
| 組み込みの委譲 | `Agent`ツール＋SubagentStart通知 | `spawn_agent`（`agent-toolkit:host-codex/SKILL.md`） | 生成`agents/<役割名>.md`が役割文書を指定 | 定義未配布 |
| `agents_server`のengine名 | `claude` | `codex` | `agy` | `opencode`（`orchestrate_model`不可） |
| ユーザーへの送達 | 後続ツールありは`send_to_user`、最終回答は通常テキスト | `commentary`と`final` | 通常の応答本文 | 通常の応答本文 |
| 構造化質問 | `AskUserQuestion` | `request_user_input`（Plan mode）・`request_user_input_async` | `agent-toolkit:confirm-with-user/SKILL.md`の固定形式 | 同左 |
| バックグラウンド実行と待機 | `Bash`背景実行＋完了通知、`atk agents wait` | `functions.exec`と`functions.wait`・`write_stdin`の二層 | 裏処理完了通知か`schedule`単発期限で再開待ち（`manage_task`反復照会は避ける）、委譲は前景`atk agents wait` | 前景`atk agents wait` |
| MCPツールの呼び方 | 直接呼出 | `functions.exec`内で`tools.mcp__<サーバー名>__<ツール名>(...)` | 直接呼出（`agents_server`のみ登録） | 未登録 |
| hook | 有り | 有り（未信頼残存時のみ`/hooks`確認） | 有り（6イベント） | なし |
| 自身の会話の記録 | SessionStart通知のtranscript絶対パス | `CODEX_THREAD_ID` | `agents_server`起動分のみ`atk agents logs <session_id>` | `ses_`開始のセッションID |

## 確かめていない範囲

AntigravityとOpenCodeの送達・構造化質問、OpenCodeの背景実行、Antigravityの圧縮後通知は設定構成からの推定であり、実機動作時はツール一覧と応答で確かめる。

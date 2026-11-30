# ホストごとの差

手順がホストで分かれる時は、下の表から自分のホストの条件と操作手順を選ぶ。
Claude Code名で示したツールは、同じ公開結果を得る手段へ読み替える。
Codexではhost-codexのツール名の読み替えを使う。

## 差の一覧

| 項目 | Claude Code | Codex | Antigravity | OpenCode |
| --- | --- | --- | --- | --- |
| `atk-mode`の届き方 | SessionStartの1行の通知でスキル`agent-toolkit:atk-mode`を起動する | SessionStartの1行の通知で`<plugin root>/skills/atk-mode/SKILL.md`を全文読む（host-codex） | SessionStartの1行の通知でスキルを起動する。長い`SKILL.md`は本文を各スキルの`<スキル名>/references/antigravity-full-instructions.md`へ分けて配置する | 設定の`instructions`へ登録した数行の案内でスキル`agent-toolkit-atk-mode`を読む |
| 会話の圧縮の後 | SessionStart（`compact`）の通知で`atk-mode`を起動し直す（host-claude-code） | SessionStart（`compact`）の通知で`atk-mode`を読み直す | 未確認 | `instructions`の案内が圧縮の後の読み直しを求める |
| `agents_server`の委譲先への届き方 | 起動の本文（委譲先の入口と役割文書） | 同左 | 同左 | 同左 |
| 組み込みの委譲 | `Agent`ツール。SubagentStartの通知で委譲先の入口を読む（host-claude-code） | `spawn_agent`（host-codex） | 生成した`agents/<役割名>.md`が役割文書を読ませる | agent-toolkitは定義を配らない |
| `agents_server`のengine名 | `claude` | `codex` | `agy` | `opencode`（`orchestrate_model`には指定できない） |
| ユーザーへの送達 | ツール呼び出しが続く本文は使える場合に`send_to_user`、最後の回答は通常のテキスト（host-claude-code） | `commentary`と`final`（host-codex） | 通常の応答本文 | 通常の応答本文 |
| 構造化質問 | `AskUserQuestion`（host-claude-code） | `request_user_input`（Plan mode）、`request_user_input_async`（host-codex） | confirm-with-userが定める質問の固定形式 | 同左 |
| バックグラウンド実行と待機 | `Bash`のバックグラウンド実行と完了通知、`atk agents wait`（host-claude-code） | `functions.exec`と`functions.wait`・`write_stdin`の二層（host-codex） | `atk agents wait`のフォアグラウンド回収 | 同左 |
| MCPツールの呼び方 | ツールとして直接呼ぶ | `functions.exec`の中から`tools.mcp__<サーバー名>__<ツール名>(...)`で呼ぶ（host-codex） | ツールとして直接呼ぶ（`agents_server`だけを登録） | 登録しない |
| hook | 有り | 有り。正規配布で信頼登録済みなら手動操作は不要。未信頼・変更済みが残る場合だけ、配布処理の診断に従い`/hooks`で確認する | 有り（6イベント） | 無し |
| 自身の会話の記録 | SessionStartが通知するtranscriptの絶対パス（review-session） | `CODEX_THREAD_ID`（同） | `agents_server`が起動した会話だけ`atk agents logs <session_id>`（同） | `ses_`で始まるセッションID（同） |

## 確かめていない範囲

AntigravityとOpenCodeの、ユーザーへの送達、構造化質問、バックグラウンド実行の値は、会話内modが無いこととhook・MCPの登録の有無から導いた推定であり、実機では確かめていない。
Antigravityの圧縮の後の通知も未確認である。
これらのホストで手順書の分岐が必要な時は、実際のツールの一覧と応答で確かめてから進める。

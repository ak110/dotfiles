# 委譲先の待機と停滞の扱い

委譲先とバックグラウンド処理の完了を漏れなく1回ずつ回収し、稼働中担当の誤停止やフォアグラウンド待機での拘束を防ぐ基準を示す。

## 待機手段の選択

| 待機対象 | 待機手段 |
| --- | --- |
| 自分が`agents_server`で起動または引き取った子 | `atk agents wait`（単独コマンドで実行） |
| 常駐の`process-loop`のオーケストレーターが起動した子 | 待たずにturnを終え、スーパーバイザーの通知で再開する |
| `handoff_from`で引き継いだ子 | `collect_handoff`（`expired`でも前任の子が残る時は`agent-toolkit:delegate/references/continuation.md`「後任の起動と子の回収」） |
| Claude Code `Agent` / バックグラウンドタスク | 完了通知（必要に応じ`atk wait-background`） |
| Codex組み込み委譲 / `exec_command` | `wait_agent` / 同一ターン内の`write_stdin`・`functions.wait` |
| ユーザー回答待ちUWI | 背景での`atk wi wait --uwi <ファイル名> --timeout <秒>` |

## 待機区間の構成

- 完了通知による自動再開とバックグラウンド実行が使える待機はバックグラウンドで起動し、使えない環境では同一ターン内で回収する。
- `atk agents wait`はパイプや外側`timeout`・無限ループで包まず単独で呼び、待機中に進められる非競合作業があれば先行実施する（レビュー対象HEADを更新した場合は稼働中レビュー担当へ追送する）。
- `notices`が届き終了行がない場合は通知を処理して待機を再発行し、結果消費の競合を防ぐため同一対象へ待機を重複起動しない。

## 完了通知を待ってターンを終える場合

自動再開が保証された待機だけが残った場面では、重複待機を起動せずターンを終える（メインは空本文またはClaude Codeの`…`、委譲先は最終行`待機中: <実行識別子>`）。

## 他の主体の作業を待つ場合

- **他の主体の作業を待つ場合**: CIは`agent-toolkit:publish-changes`の`wait-ci`で待ち、その他は完了・失敗・停滞を終了条件に含めた上限付きバックグラウンド待機を使う（固定`sleep`は数秒のレート制限待ち等に限定する）。

### 成果物側の観測

共有ディレクトリの更新時刻だけで生存を推測せず、自分の呼び出しが返した識別子と`atk agents show`の活動状態（API自動再試行中・利用上限待機中・ツール実行中は正常稼働として待つ）で切り分ける。
  本当に無活動で停滞が確定した自分が所有するタスクだけを停止して引き取り、他セッション所有のプロセスは停止しない。

## 終了コードと呼び出しの失敗

- `atk agents wait`の終了コード`8`は先行待機がロック保持中のため先行出力または案内済み`agent_message_path`を読み、`10`や対象0件終了は作業失敗ではないため`atk agents list`で存在を確かめる。
- 外側バックグラウンドタスクの`killed`通知時は子プロセスの生存を確認し、未回収なら同じ識別子やSHAで監視だけを再開する。

### 追送の配送が未確定の場合

`send_message`がタイムアウトや`reply_ambiguous`になった時は無闇に再送せず、`atk agents show <session_id> --delivery-id <delivery_id>`で`delivery.mark`を確認する。
`accepted`なら待機し、`not_delivered`なら同一`delivery_id`で再送し、`unconfirmed`なら`session-review-prepare --agents-session-id <session_id> --conversation-only`で到着を確認する。

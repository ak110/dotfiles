# 委譲先の待機・継続・復旧

委譲先とバックグラウンド処理の完了を漏れなく1回ずつ回収し、稼働中の担当の誤停止、二重実行、書き込みの競合を防ぐ基準を示す。

## 待機手段の選択

| 待機対象 | 待機手段 |
| --- | --- |
| 起動時に自動再開の案内を受けた担当が、自分で起動した子を待つ時 | 最終行を`待機中: <子のID>`（複数はカンマ区切り）として終え、再開の伝言で結果を受け取る（先に終わった子の結果は、残りの子が動いていても数分で届く） |
| 引き継いだ子を待つ時、自動再開の案内がない会話で子を待つ時 | `atk agents wait`（単独コマンドで実行） |
| 満員で断られた起動の空き | 同じ`atk agents wait`（待つ担当がいなくても待てる。`status: vacancy`の行が出たら、始めたい順に、断られるまで続けて頼む） |
| 常駐の`process-loop`のオーケストレーターが起動した子と、断られた起動の空き | 待たずにターンを終え、スーパーバイザーの通知で再開する |
| Claude Code `Agent` / バックグラウンドタスク | 完了通知（必要に応じ`atk wait-background`） |
| Codex組み込み委譲 / `exec_command` | `wait_agent` / 同一ターン内の`write_stdin`・`functions.wait` |
| ユーザー回答待ちUWI | 背景での`atk wi wait --uwi <ファイル名> --timeout <秒>` |

## 待機区間の構成

- 待機コマンドを使う場合、完了通知による自動再開とバックグラウンド実行が使える待機はバックグラウンドで起動し、使えない環境では同一ターン内で回収する。
  Antigravityでは裏で動かしたコマンドの完了が自動で届くため、完了を待つだけの`schedule`を重ねない。
  知らせが届かない時に備える期限は、処理を始める`run_command`の`NotificationTimeoutSeconds`に、見込みの所要を超える秒数で置く（`atk agents wait`は1800）。
  期限の知らせで再開したら、同じ応答で状態を1回確かめ、まだ動いていれば`TimerCondition`にその処理のIDを指定した`schedule`を1つ置く。
  期限を付けずに始めた処理を待つ時も、同じ`schedule`を1つ置く。
- `atk agents wait`はパイプや外側`timeout`・無限ループで包まず単独で呼び、待機中に進められる非競合作業があれば先行実施する（レビュー対象HEADを更新した場合は稼働中レビュー担当へ追送する）。
- 途中で再開したら、届いた結果と通知で進められる作業をしてから、残りの子を待つ。
  結果消費の競合を防ぐため同一対象へ待機を重複起動しない。

## 完了通知を待ってターンを終える場合

自動再開が保証された待機だけが残った場面では、重複待機を起動せずターンを終える（メインは空本文またはClaude Codeの`…`、委譲先は最終行`待機中: <実行識別子>`）。

## 他の主体の作業を待つ場合

CIは`agent-toolkit:publish-changes`の`wait-ci`で待ち、その他は完了・失敗・停滞を終了条件に含めた上限付きバックグラウンド待機を使う（固定`sleep`は数秒のレート制限待ち等に限定する）。

### 成果物側の観測

共有ディレクトリの更新時刻だけで生存を推測せず、自分の呼び出しが返した識別子と`atk agents show`の活動状態（API自動再試行中・利用上限待機中・ツール実行中は正常稼働として待つ）で、動いているかを見分ける。
本当に無活動で停滞が確定した自分が所有するタスクだけを停止して引き取り、他セッション所有のプロセスは停止しない。

## 終了コードと呼び出しの失敗

- `atk agents wait`の終了コード`8`は先行待機がロック保持中のため先行出力または案内済み`agent_message_path`を読み、`10`や対象0件終了は作業失敗ではないため`atk agents list`で存在を確かめる。
- 外側バックグラウンドタスクの`killed`通知時は子プロセスの生存を確認し、未回収なら同じ識別子やSHAで監視だけを再開する。

### 追送の配送が未確定の場合

`atk agents send-message`がタイムアウトや`reply_ambiguous`になった時は無闇に再送せず、`atk agents show <session_id> --delivery-id <delivery_id>`で`delivery.mark`を確認する。
`accepted`なら待機し、`not_delivered`なら同一`--delivery-id`で再送する。
`unconfirmed`なら`atk run-script session-review-prepare -- --agents-session-id <session_id> --conversation-only`で到着を確認する。

### 起動の成否が不明な時

`atk agents start-submit`の結果が`full`なら、担当も受付の記録も作られていないので、空いた後に同じ要求IDで出し直せる。
`unknown`なら、起動を依頼したセッションで同じ要求IDを`atk agents start-status`に渡して照会し、分かるまで別のIDで起動しない。
一覧にないことや時間切れだけでは、起動しなかったとは扱わない。
`started`は起動の成立だけを示すので、担当の状態は返った`session_id`を`atk agents show`で確かめる。
過去の受付は、状態ディレクトリの`services/agents-server/start-requests/<要求ID>`と`agents-server.log`で確かめる。
分からないままなら、委譲先は要求IDと診断を委譲元へ返し、最上位ではその起動を保留して他の作業を続ける。

## 継続と新規起動

- 同じタスクの未完作業・指摘対応・`再レビュー`で工程（`--step`）が一致する間は、同一`session_id`へ`atk agents send-message`で差分だけを追送する。
  配送が未確定の追送がある時は「追送の配送が未確定の場合」で先に確定させる。
- 工程の変更・独立性が必要な別観点レビュー・前提崩壊・`context_handoff`・作業ディレクトリ消失時は新規起動（または前任終了確認後の`atk agents start --handoff-from <前任ID>`）へ切り替える。
- 安全方針拒否を隠して別モデルへ迂回させることはせず、質問や提案のたびに稼働中担当を強制終了しない。
- Codex組み込み委譲と、`atk agents show`の`ownership`が`owner_lost`の担当では、元担当の終了と書込解放を確かめるまで同じ作業ツリーへ新担当を重ねない。

## 後任の起動と子の回収

- 前任へ未達となった`reply_handoff_required`の指示は候補適合を確認して後任へ1回送り、終了済み担当から別作業を引き継ぐ時だけ、`atk agents send-message`へ`--new-assignment`を付ける。
- `--handoff-from`で引き継いだ子は`atk agents wait`で回収し、停止担当の成果が既に完成条件を満たしていれば再起動せず引き取る。
  別の会話として始まった後任に前任の子が見えない時は、`atk agents transfer-ownership --predecessor-session-id <前任のID>`で引き取り、`atk agents wait`で受け取る。

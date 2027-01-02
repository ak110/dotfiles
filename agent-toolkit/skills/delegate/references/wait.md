# 委譲先の待機・継続・復旧

委譲先とバックグラウンド処理の完了を1回ずつ回収し、誤停止、二重実行、書き込みの競合を防ぐ基準を示す。

## 待機手段の選択

| 待機対象 | 待機手段 |
| --- | --- |
| 起動時に自動再開の案内を受けた担当が、自分で起動した子を待つ時 | 最終行を`待機中: <子のID>`（複数はカンマ区切り）として終え、再開の伝言で結果を受け取る（先に終わった子の結果は、残りの子が動いていても数分で届く） |
| 引き継いだ子を待つ時、自動再開の案内がない会話で子を待つ時 | `atk agents wait`（単独コマンドで実行し、前景と裏は「待機区間の構成」で選ぶ） |
| 満員で断られた起動の空き | 同じ`atk agents wait`（待つ担当がいなくても待てる。`status: vacancy`の行が出たら、始めたい順に、断られるまで続けて頼む） |
| 常駐の`process-loop`のオーケストレーターが起動した子と、断られた起動の空き | 待たずにターンを終え、スーパーバイザーの通知で再開する |
| Claude Code `Agent` / バックグラウンドタスク | 完了通知（必要に応じ`atk wait-background`） |
| Codex組み込み委譲 / `exec_command` | `wait_agent` / 同一ターン内の`write_stdin`・`functions.wait` |
| ユーザー回答待ちUWI | 背景での`atk wi wait --uwi <ファイル名> --timeout <秒>` |

## 待機区間の構成

- 起動時の案内が1回の待ちを4分半以内とするClaude Codeの委譲先は、その案内の待ち方に従う（キャッシュの保持が5分で、それより長く待つと会話全体を書き直すため）。
- ほかのClaude Codeの委譲先は、待つ間に進める作業の有無と所要で、前景と裏を選ぶ。
  裏で動かすと、待つだけの応答と出力を読む応答が増えるためである。
  - 進める作業がなく、中断後に再開できる待機（`atk run-script wait-ci`、単体監視の`gh run watch --interval 15`、自動再開で待てない`atk agents wait`）か、10分以内に終わる見込みの処理: Bashの`timeout: 600000`の前景で動かす。
    `wait-ci`には`--timeout 540`、`atk agents wait`には`--foreground`を渡し、上限で返ったら同じ引数で待ち直す。
  - 並行して進める作業があるか、10分を超えうるうえ途中で切れるとやり直しになる処理（`atk lane land`など）: `run_in_background`で動かし、完了の通知で結果を読む。
    待つ間は、出力ファイルの読み直しや`sleep`の繰り返しで進み具合を確かめず、通知を待つ（確かめるたびに費用がかかる）。
- ユーザーと対話するメインの会話は、完了通知で再開できる待機コマンドをバックグラウンドで起動する。
  バックグラウンド実行か完了通知がない環境では、同一ターン内で回収する。
  Antigravityでは裏で動かしたコマンドの完了が自動で届くため、完了を待つだけの`schedule`を重ねない。
  知らせが届かない時に備える期限は、処理を始める`run_command`の`NotificationTimeoutSeconds`に、見込みの所要を超える秒数で置く（`atk agents wait`は1800）。
  期限の知らせで再開した時（状態を1回確かめ、まだ動いている時）と、期限を付けずに始めた処理を待つ時は、`TimerCondition`にその処理のIDを指定した`schedule`を1つ置く。
- `atk agents wait`はパイプや外側`timeout`・無限ループで包まず単独で呼び、同一対象へ重ねて起動しない。
  待つ間と途中で再開した時は、進められる作業を先に行う（レビュー対象HEADを更新した場合は稼働中レビュー担当へ追送する）。

## 完了通知を待ってターンを終える場合

自動再開が保証された待機だけが残れば、ターンを終える（メインは空本文またはClaude Codeの`…`、委譲先は最終行`待機中: <実行識別子>`）。

## 他の主体の作業を待つ場合

CIは`agent-toolkit:publish-changes`の`wait-ci`で待ち、その他は完了・失敗・停滞を終了条件に含めた上限付きの待機を使う（前景と裏の選び方は本書「待機区間の構成」）。

### 成果物側の観測

生存は共有ディレクトリの更新時刻でなく、自分の呼び出しが返した識別子と`atk agents show`の活動状態（API自動再試行中・利用上限待機中・ツール実行中は正常稼働として待つ）で見分ける。
無活動で停滞が確定した、自分が所有するタスクだけを停止して引き取る。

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

- 同じタスクの未完作業・追加の調査・指摘対応・`再レビュー`と、関連の近い次の仕事で工程（`--step`）が一致する間は、同一`session_id`へ`atk agents send-message`で差分だけを追送する。
  配送が未確定の追送がある時は「追送の配送が未確定の場合」で先に確定させる。
- 工程の変更・独立性が必要な別観点レビュー・前提崩壊・`context_handoff`・作業ディレクトリ消失時は新規起動（または前任終了確認後の`atk agents start --handoff-from <前任ID>`）へ切り替える。
- 安全方針拒否を隠して別モデルへ迂回させない。
- Codex組み込み委譲と、`atk agents show`の`ownership`が`owner_lost`の担当では、元担当の終了と書込解放を確かめるまで同じ作業ツリーへ新担当を重ねない。

## 後任の起動と子の回収

- 前任へ未達となった`reply_handoff_required`の指示は候補適合を確認して後任へ1回送り、終了済み担当から別作業を引き継ぐ時だけ、`atk agents send-message`へ`--new-assignment`を付ける。
- `--handoff-from`で引き継いだ子は`atk agents wait`で回収し、停止担当の成果が既に完成条件を満たしていれば再起動せず引き取る。
  別の会話として始まった後任に前任の子が見えない時は、`atk agents transfer-ownership --predecessor-session-id <前任のID>`で引き取り、`atk agents wait`で受け取る。

# WIの待ちと押さえ、frontmatterの値の効果

WIを「今は着手しない」状態に置く担当と、frontmatterの値を選ぶ担当が、設定すると何が起きるかを1か所で確かめるための資料である。
手段や値を名前の語感で選ばず、下の表の「何が起きるか」と「いつ選定に戻るか」で選ぶ。
`atk wi add`・`atk wi edit`・`atk wi return-to-inbox`・`atk wi hold`の`--help`と、規範の他の節はこの資料を参照する。

## 待ちの手段

待ちは次の3つだけで表す。
どれにも当たらない待ちは作らない。
作業で解ける条件（競合の解消、ブランチの追随、CI・検証の修正、負荷が下がる、別の担当が通知する、特定の時間帯になるなど）は、その場で作業するか、条件を作る作業を担当に割り当てるか、測り方を変えて条件を要らなくする。
割り当てた後に実行できないと分かったときは、理由がユーザーの判断・認可ならUWIへの依存に、先行WIなら依存に置き換える。

| 待つもの | 設定 | 何が起きるか | いつ選定に戻るか |
| --- | --- | --- | --- |
| 先行WIの終了 | `atk wi set-dependencies <WI> --add <先行WI>...`（`depends_on`。既存の依存を保って加える） | 先行WIが終了するまで`blocked`になる | 先行WIが終了した後の次の選定 |
| 既に分かっている時刻（利用枠の回復時刻、公開の予定日、観測に必要な稼働時間の終わりなど） | `--cooldown-until <時差付き時刻> --cooldown-reason <根拠の時刻と出所>`（`cooldown_until`・`cooldown_reason`） | 期限まで`blocked`になる。根拠は`atk wi list`に期限と並ぶ | 期限を過ぎた後の次の選定 |
| 時刻の分からない外部の出来事（上流の版の公開など） | `--recheck`（`cooldown_until`・`cooldown_recheck`）。本文に`## 再確認の手順`（条件を確かめるコマンドか手順）が要る | ツールが期限を24時間後に、`cooldown_recheck`を待ち直した回数にする。エージェントは日付を選ばない | 期限を過ぎた後の次の選定。オーケストレーターが再確認の手順で条件を確かめ、成り立てば通常どおり割り当て、成り立たなければ同じ指定で待ち直す |
| ユーザーの回答（判断・資料・認可） | 事前承認型UWIを保存し、元の項目の`depends_on`へ加える（manage-wiの「承認型UWIと元項目」） | UWIが未回答の間、元の項目は`blocked`になる | 回答でUWIが終了した後の次の選定 |

- 冷却期限の3つの設定は`atk wi add`・`atk wi edit`・`atk wi return-to-inbox`で共通である。
  待ちは明示したときだけ変わる。
  着手と、待ちを指定しない`return-to-inbox`は期限・根拠・回数を保ち、外すときは`atk wi edit`か`return-to-inbox`に空文字列の`--cooldown-until ''`を渡す。
  `processing`の項目にも`atk wi edit`で待ちを付けられる。
  `adopt`・`reject`は待ちを外す。
- 再確認の待ち直しが続くことは、上流を待つ項目では正常である。
  `cooldown_recheck`が7以上の項目は`atk status`の要対応に出る。
  process-loopの稼働中はオーケストレーターが待ち続けるか取り下げるかを決め、process-loopを使わないときは作業者が決める。
  オーケストレーターの処置は`agent-toolkit:process-loop-upkeep/SKILL.md`「キューの再判定（`queue`）」にある。
- 見送るときは上の3つのどれかを設定し、理由を1行だけ本文の`## 処理結果`に残す。
  本文に見送りの記録、拾い直す契機、拾い直す主体を書く慣例は使わない。

## 押さえ

エージェントが項目を押さえる手段は、着手の所有だけである。

| 手段 | 設定 | 何が起きるか | いつ戻るか |
| --- | --- | --- | --- |
| 着手の所有 | `atk wi start-processing <WI>`、新規は`atk wi add --start-processing`（`owner`） | `processing`になり選定の候補から外れる。本文は`atk wi edit`で編集でき、既存の待ちは保たれる。所有を持つ会話は`atk wi rm`で削除できる | 作業を続けないなら担当が`atk wi return-to-inbox`で戻す。所有者が終わったと所有者のホストで確かめた項目は照会が自動で戻す |
| ユーザーの保留 | ユーザーが`atk serve`か端末で`atk wi hold`を実行する（`hold`） | ユーザーが解くまで選定の候補から外れる | ユーザーが`atk wi unhold`か画面で解いたとき。エージェントは解かない |

- 調査、本文の修正、マージ用への更新、代表へまとめる間に項目を押さえるときも、着手する。
- エージェント環境の`atk wi hold`・`atk wi unhold`・`atk wi add --hold`・`hold`からの`atk wi start-processing`は、`--user-instruction`がなければ拒否される。
  `--user-instruction`は、ユーザーが会話で明示に「保留して」（解除なら「解除して」）と指示したときだけ付け、その保留はユーザーの保留として扱う。
- 担当交代の後任と、再開した会話（`--resume`、会話の圧縮で会話IDかプロセスが変わった会話）は、`processing`の項目へ`atk wi start-processing`を実行して所有を移す。
  受け付けるのは所有を持つ会話（着手した会話か、委譲元が着手のidを控えている会話）と、所有の会話IDと同じ会話だけである。
  移す前に所有が戻されていたら、通常の着手として取り直す。

### 所有の判定

所有に期限はない。
止まっていただけの作業を時刻で戻すと、別の担当が重ねて始めるためである。
判定は所有者のホストで、そのホストの所有者についてだけ行い、`atk wi list`・`atk status`・スーパーバイザーの定期の照合・agents_serverの照会が実行する。

| 所有者の種類（`owner.kind`） | 戻す条件 | 生きているとする条件 |
| --- | --- | --- |
| `delegate`（agents_serverの委譲先。一覧ではレーンの所有登録の担当を`lane`と表示する） | agents_serverの登録から消えたか明示に停止された。保持期限の失効で解放され、その会話を続けられる委譲元もこのホストで終わったと確かめた | 登録に残っている（終了しても登録に残る間は戻さない。担当交代の間に戻らない）。保持期限の失効で解放されても、委譲元が続いているか確かめられない間は戻さない |
| `process_loop`（スーパーバイザーの会話IDでの着手） | スーパーバイザーの記録の会話IDが別の値に変わった | 会話IDが一致しスーパーバイザーが稼働中。停止中は判定できない（再起動の間に戻さない） |
| `conversation`（対話の会話） | 着手時に記録した会話のプロセスの終了を確かめた | プロセスが存在する。照会した会話自身の所有は生きているとし、プロセスが変わっていれば記録を更新する |
| `user`（エージェント環境でない着手） | 戻さない | 判定できない |

一覧の`owner_status`（`--jsonl`は`owner.status`）は次の4つである。
別ホストの所有者の種類は記録どおりに出す（手元の登録で`lane`と推測しない）。
`alive`・`other_host`・`unknown`はオーケストレーターが選定の対象にせず、戻さない。

- `alive`: 同じホストで生存を確かめた。
- `other_host`: 別のホストが所有している。
  確認も作らない。
  所有者が終わった項目は、そのホストで次に照会を実行したときに戻る。
  オーケストレーターは`atk wi reconcile-remote`で所有者のホストに所有を確かめさせて引き取る。
- `unknown`: 同じホストで、記録がないなどの理由で生死を確かめられない。
- `ended`: 所有者の終了を確かめた。
  次の照会で`inbox`へ戻る。

着手から24時間以上たった処理中（`alive`・`other_host`）と`unknown`の処理中は`atk status`の要対応に出て、オーケストレーターが処置する。
処置の手順は`agent-toolkit:process-loop-upkeep/SKILL.md`「キューの再判定（`queue`）」にある。
ユーザーにしか決められない時（ユーザー自身の着手を戻すかなど）だけ、UWIで尋ねる。
戻すときは`atk serve`のWI詳細の「inboxへ戻す」か`atk wi return-to-inbox`を使う。

旧版が書く`lease`（期限付き）を持つ項目は、旧版と同じ期限と委譲先の消失で戻り、照会した会話自身かスーパーバイザーが自分の会話IDのリースを見つけると`owner`へ移る。

## frontmatterの値

エージェントが選んで設定する値と、設定すると何が起きるかを示す。
ツールが書く値（`owner`、`lease`、`cooldown_recheck`、`detailed`、`target_commit`、`proposal_fingerprint`、`draft_retry_fingerprint`、`submitter_session`、承認の記録など）は手で書かない。

| 値 | 設定すると何が起きるか |
| --- | --- |
| `target_repo`・`target_branch` | 処理するリポジトリと系統が決まり、その対象の選定にだけ入る |
| `type` | `awi`は実装の候補、`uwi`はユーザーへの問いとして扱われる |
| `depends_on` | 依存先が終了するまで`blocked`になる（上の「待ちの手段」） |
| `cooldown_until`・`cooldown_reason` | 期限まで`blocked`になる。CLIの指定でだけ設定する（上の「待ちの手段」） |
| `source` | 由来として一覧に出て、`--source`で一覧を限定できる。処理の順序は変えない |
| `proposal_id` | 同じ識別子の再投入を照合し、内容が変われば保存を拒否する |
| `question_type`・`choices` | UWIの回答の形式（事前承認、事後承認、報告など）と選択肢が決まる |
| `scope`・`run_skill_report` | 報告と判断を求めるUWIを区別し、対象の作業へ対応付ける |
| `merge_branch`・`merge_ci_workflow`・`merge_local_verification` | マージ用AWIとして取り込み待ちになり、取り込み前の照合（`atk wi verify-merge`）の対象になる |
| `repair_kind`・`repair_target` | 処理を再開するための修復の種別と元の項目を示し、修復の選定に使われる |
| `alert_keys`・`github_source` | 同じ警告と外部報告の再起票を防ぐ照合に使われる |

# WIの待ちと押さえ、frontmatterの値の効果

## 待ちの手段

待ちは次の3つだけで表す。
どれにも当たらない待ちは作らない。
作業で解ける条件（競合の解消、ブランチの追随、CI・検証の修正、負荷が下がる、別の担当が通知する、特定の時間帯になるなど）は、その場で作業するか、条件を作る作業を担当に割り当てるか、測り方を変えて条件を要らなくする。
割り当てた後に実行できないと分かったときは、理由がユーザーの判断・認可ならUWIへの依存に、先行WIなら依存に置き換える。

| 待つもの | 設定 | 何が起きるか | いつ選定に戻るか |
| --- | --- | --- | --- |
| 先行WIの終了 | `atk wi set-dependencies <WI> --add <先行WI>...`（`depends_on`。既存の依存を保って加える）。他のWIの採否を決めることが仕事のWIは、相手を依存に入れると互いに進まないため本文に挙げ、依存には先行の成果が要る相手だけを入れる | 先行WIが終了するまで`blocked`になる | 先行WIが終了した後の次の選定 |
| 既に分かっている時刻（利用枠の回復時刻、公開の予定日、観測に必要な稼働時間の終わりなど） | `--cooldown-until <時差付き時刻> --cooldown-reason <根拠の時刻と出所>`（`cooldown_until`・`cooldown_reason`） | 期限まで`blocked`になる。根拠は`atk wi list`に期限と並ぶ | 期限を過ぎた後の次の選定 |
| 時刻の分からない外部の出来事（上流の版の公開など） | `--recheck`（`cooldown_until`・`cooldown_recheck`）。本文に`## 再確認の手順`（条件を確かめるコマンドか手順）が要る | ツールが期限を24時間後に、`cooldown_recheck`を待ち直した回数にする。エージェントは日付を選ばない | 期限を過ぎた後の次の選定。オーケストレーターが再確認の手順で条件を確かめ、成り立てば通常どおり割り当て、成り立たなければ同じ指定で待ち直す |
| ユーザーの回答（判断・資料・認可） | 事前承認型UWIを保存し、元の項目の`depends_on`へ加える（manage-wiの「承認型UWIと元項目」） | UWIが未回答の間、元の項目は`blocked`になる | 回答でUWIが終了した後の次の選定 |

- 冷却期限の3つの設定は`atk wi add`・`atk wi edit`・`atk wi return-to-inbox`で共通である。
  待ちは明示したときだけ変わる。
  着手と、待ちを指定しない`return-to-inbox`は期限・根拠・再確認の回数を保ち、外すときは`atk wi edit`か`return-to-inbox`に空文字列の`--cooldown-until ''`を渡す。
  `processing`の項目にも`atk wi edit`で待ちを付けられる。
  `adopt`・`reject`は待ちを外す。
- `processing`のAWIに`atk wi edit`か`atk wi return-to-inbox`で既知の期限を付けるたびに、見送りを1回数える（`cooldown_count`）。
  着手前の期限、`--recheck`、依存は数えない。
  3回目は保存できない。
  できた分を採用して残りの具体的な修正案を別のAWIにするか、不採用にするか、ユーザーの判断が要れば事前承認型UWIへの依存にする。
  採否を確定すると見送りの回数を消す。
  期限の解除、期限なしの差し戻し、保留の解除で回数を消すのは、ユーザー自身が操作したときだけである。
- 再確認の待ち直しが続くことは、上流を待つ項目では正常である。
  `cooldown_recheck`が7以上の項目は`atk status`の要対応に出る。
  process-loopの稼働中はオーケストレーターが待ち続けるか取り下げるかを決め、process-loopを使わないときは作業者が決める。
  オーケストレーターの処置は`agent-toolkit:process-loop-upkeep/SKILL.md`「キューの再判定（`queue`）」にある。
- 見送るときは上の3つのどれかを設定し、理由を1行だけ本文の`## 処理結果`に残す。
  本文に見送りの記録、拾い直す契機、拾い直す主体を書く慣例は使わない。

### 後回し

AWIに`when_idle: true`を付けると、同じリポジトリの全系統で、印のない着手可能な未着手AWIと、ユーザーの未処理の投稿がある`inbox`のUWI（報告用を除く）を優先する。
これらがある間、ほかの着手条件を満たした後回しの項目は`when-idle`で待ち、候補表にはその件数だけが出る。
冷却中の項目はこの件数に含めず、印付き同士では待たない。
処理中・マージ用・印のない未終了項目が依存するAWIは、印があっても待たない。
印を外すには`atk wi edit`の原稿で`when_idle: false`を指定する。

## 押さえ

必要なときは`agent-toolkit:manage-wi-records/references/wi-fields.md`の同名の節を読む。

### 所有の判定

必要なときは`agent-toolkit:manage-wi-records/references/wi-fields.md`の同名の節を読む。

## frontmatterの値

必要なときは`agent-toolkit:manage-wi-records/references/wi-fields.md`の同名の節を読む。

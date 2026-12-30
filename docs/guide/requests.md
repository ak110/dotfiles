# 作業の頼み方と回答

## 頼み方を選ぶ

```mermaid
flowchart TD
  Q1{"決まった作業を一定間隔で？"}
  Q1 -->|"はい"| CRON["atk run-skillをcronに登録"]
  Q1 -->|"いいえ"| Q2{"今すぐ結果が要る？"}
  Q2 -->|"はい"| CHAT["会話で頼む"]
  Q2 -->|"いいえ"| ADD["AWIを登録"]
  ADD --> Q3{"処理のさせ方"}
  Q3 -->|"AWIが続けて来る"| DAEMON["process-loopを常駐（atk wi process-loop run）"]
  Q3 -->|"今あるAWIと途中で届いたものを片付くまで"| LOOP["/agent-toolkit:process-loop"]
  Q3 -->|"たまった数件だけ"| WI["/agent-toolkit:atk-mode process-wi"]
```

手順は[会話で頼む](#会話で頼む)、[AWIを登録する](#awiを登録する)、[process-loopを始める](process-loop.md#始める)、[今あるAWIをまとめて処理する](#今あるawiをまとめて処理する)、[定期的に実行する](#定期的に実行する)にある。

## 会話で頼む

困っていることと、いつまでにどんな結果が要るかを書くと、手段はエージェントが選ぶ。
使う環境・場所・ツールを指定するとそのとおりに使われ、替える必要がある時は先に確認が届く。

| 言い方の例 | 起きること |
| --- | --- |
| 「一覧を日付順に並べたい」 | AWIとして登録される |
| 「一覧を開けず、今の集計を続けられない」 | その場で直す |
| 「処理中の分も含め、今から公開を見合わせたい」 | process-loopに伝えて届いたことを確かめる |
| 「process-loopの進み具合を知りたい」 | 調べて答える |

「起票だけ」「照会だけ」「公開しない」と書けば、その範囲で止まる。
`/agent-toolkit:atk-mode implement --uwi <要求>`では方針確認後の質問と完了報告が1つのUWIに届き、`atk serve`で答えると続きが進む。
会話は開いたままにする。
Codexでは`/agent-toolkit:`を`$`に替える。

| 入力 | すること |
| --- | --- |
| `/agent-toolkit:continue` | 利用上限や割り込みで止まった作業を続ける |
| `/agent-toolkit:atk-mode review-session` | 今のセッションを振り返り、対策をAWIに登録する |
| `/agent-toolkit:atk-mode export-session` | セッションの記録をMarkdownに書き出す |

## AWIを登録する

| 方法 | 向く時 |
| --- | --- |
| `/agent-toolkit:atk-mode add-awi-by-user <要求>` | 要件を会話で詰めたい |
| `atk serve`の「新規追加」 | 画面で書きたい。対象リポジトリを「おまかせ」にすると、関係のない話をまとめて書いても、process-loopが話ごとに行き先を決めて分ける |
| `atk wi add --body-file <本文>` | 書き終えた本文がある |
| 件名が`AWI: <題名>`の[自分宛てのメール](settings.md#メールでの回答) | `atk serve`を開けない |

自分で登録するときは`--source`を省く。
一覧の`human`は自分で登録したもの（`source`が未設定か空）、`agent`は依頼してエージェントが書いたものを含むエージェント起票分（旧値`human`・`user`を含む非空）、`all`は全件を選ぶ。
`implement`や`add-awi-by-user`はその作業で作ったWIを選ぶ。

CLIでは、指定した分類か作業名のどれかに当たるもの（指定がなければ全件）から、`!`を付けた作業名をすべて除く。
例えば`atk wi list '--source=!implement' '--source=!session-review'`なら両方の作業を除く。
一括削除の前に同じ条件で一覧を確かめる。

### 開始条件と優先度

`--`で始まる指定は`atk wi add`に付ける。

- 実装の前に方針を確かめたい時は`--confirm-plan`を付ける（画面では「方針を確認してから進める」を選ぶ）。
  方針案がUWIで届き、合意の後に進む
- 始める時刻を決める時は`--cooldown-until '<時差付きの日時>' --cooldown-reason '<根拠>'`を付ける
- PyPIかnpmの新しいバージョンを待つ時は、本文に`## 再確認の手順`を書いて`--wait-release 'pypi:dill@0.4.1'`のように確かめ終えたバージョンを付けると、それより新しいバージョンの公開から1日以上たった時だけ着手される。
  旧い系列だけに出る修正済みバージョンには気付かないので、その時は`--recheck`を使う
- ほかの外の出来事を待つ時は、本文に`## 再確認の手順`を書いて`--recheck`を付けると、24時間ごとに確かめる
- 優先度`priority`は`high`・`normal`・`low`である。
  `high`は、数時間の遅れで期限を過ぎる、作業が止まり続ける、データが失われる時と、ほかより先に進めたい時に使い、急ぐ理由を本文に書く。
  理由が読み取れない`high`は`normal`に戻されることがある
- 「公開後の確認: 」で始まるAWIは、公開した後にしか確かめられない条件を期日に確かめるためにエージェントが作る

### 登録後の変更と保留

- `inbox`か`hold`の間は`atk serve`の詳細で`## ユーザーコメント`を書き、`/agent-toolkit:atk-mode process-user-comments`で本文に反映する。
  書いている間に始められないよう、先に`hold`にする
- `processing`になった後は、新しいAWIを登録する
- `hold`は自分で置いて自分で解く（`atk wi hold`・`atk wi unhold`）
- コメントに操作・対象・範囲を具体的に書くと、その範囲の外部操作の承認になる。
  「進めて」だけでは承認にならない

### ファイルを添付する

本文の`attachment:ファイル名`は画像かリンクになる。
`.txt`と`.md`はダイアログで原文（UTF-8）を読める。
添付はWIと一緒にGitで同期し、外しても履歴に残るため、実データを除いておく。
テキスト中のAPIキーなどは`[伏せた秘匿値: 名前]`に替えて保存する。
画像に写った値は伏せられないため、添付前に消す。
上限は1ファイル5MB、1件20MB、全体500MB。

## UWIに答える

全リポジトリの質問と未読の報告・返事は`atk serve`の「判断待ち」に集まる。
元のAWIが記録されていれば、本文の上でその依頼部分を読める。
過去の本文や別のWIの続きは`atk wi show <WI> --thread`で見る。
端末では`atk wi answer`で現在のリポジトリの分に順に答える。

- 自由記述で質問や異論も伝えられる
- 判断は今回限り。
  続けて使うなら「今後も」と適用範囲を書く
- 報告は「確認した」で閉じる。
  閉じた後の返信もエージェントが扱う
- Microsoft 365の自分宛てのメールでも答えられる（[要ログイン](settings.md#メールでの回答)）

## 書きかけの入力

`atk serve`の未送信・未保存の入力は、同じブラウザーに90日残る（設定の秘密の値を除く）。
入力・選択・添付で上書きされる前に「前回の書きかけを戻す」を押す。

## 今あるAWIをまとめて処理する

対象リポジトリのセッションで実行する。

| 入力 | 動き |
| --- | --- |
| `/agent-toolkit:process-loop` | 途中で届いたAWIも含めて片付くまで続ける。セッションが落ちた時は自分で起動し直す |
| `/agent-toolkit:atk-mode process-wi` | 今あるAWIを並列に処理する |
| `/agent-toolkit:atk-mode process-wi single-lane` | 1つのセッションで順に処理する |
| 上の`process-loop`と`process-wi`に`all-repos`を付ける | 登録した全リポジトリが対象 |

process-loopが常駐しているリポジトリでは、取り込みと公開は常駐に任せて終わる。

## 定期的に実行する

cronに登録する例は次のとおりである。

```bash
PATH=/home/user/.local/bin:/usr/local/bin:/usr/bin:/bin
0 3 */3 * * atk run-skill --target-repo /home/user/repo my-skill >/dev/null
```

`PATH`には`atk`・`claude`・`codex`の場所を入れる。
標準出力を捨てておくと、失敗した時だけメールが届く。
結果は報告用UWIで届き、会話を続けるコマンドが載る。
壊すおそれのある操作は実行せずUWIで尋ね、承認すると次の実行で行う。

## ほかの端末と同期する

`atk wi pull`で受け取り、`atk wi commit`でprivate-notesの未コミットの変更（WI・レビュー記録・設定・添付など）をまとめて送る。
送る前の確認には次を使う。

```bash
git -C "$(atk config get private_notes)" status --short
```

この一覧に出ないGitの無視対象と共有先の更新が重なると、同期が止まる。
診断に出た無視対象をprivate-notesの外へ移す。

### 同期していない環境へ移す

1. 移す元で`atk wi show --all`の出力を保存する。
   1件だけ移す時は全項目を含む`atk wi show --full <WI>`を使う
2. 移す先で`atk wi add --batch --body-file <出力>`か画面の「一括登録（show形式）」で登録する
3. 添付は別に渡して`atk wi attach`で付ける（`history.md`は予約名のため別の名前にする）
4. 移す先の内容を確かめてから、移す元で`atk wi rm`を実行する

## 困った時

### 採用か不採用が断られ、`conflict-<ID>.md`が添付されている

2つの端末で同じWIを変えた状態である。
本文と添付を読み、足りない内容を`atk wi edit`で本文へ移し、`atk wi detach <WI> <添付名>`で外す。

### 昔のWIが一覧にない

採用・不採用から30日を過ぎたWIは、2027年1月3日からGitの履歴へ移る。
`atk wi grep --summary-only --state=all <語>`で探し、`atk wi show <WI>`で読む。
やり直す時は`atk wi return-to-inbox --state=adopted <WI>`（不採用なら`--state=rejected`）を実行する。

### `processing`のまま進まない

着手した端末の`atk`が担当の終了を確かめると、自動で`inbox`に戻る。
対象のリポジトリで`atk wi list`を実行して所有者の端末を確かめ、その端末でも`atk wi list`を実行する。
それでも戻らない時は`atk status`の要対応を見る。

着手した端末を起動できない時は、process-loopが動く場所を`atk wi process-loop status`で、各場所の対象を`atk config repos list`で確かめる。

- 対象にしている場所があれば、戻さずprocess-loopに任せる
- どこも動いていないか、動いている全部の場所で対象外なら、WIの詳細の「inboxへ戻す」を押す
- 確かめられない場所が残る間は、作業が重複するため戻さない

### マージ用AWIを普通の作業に戻したい

マージ用AWIは、実装を終えて取り込みを待つAWIである。
先頭のfrontmatterに`merge_branch: ""`、その後に残したい本文と`## ユーザーコメント`を全部書いた原稿を作る。
保存すると、WIの本文は原稿の内容に置き換わる。
`atk wi edit <WI> --body-file <原稿> --dry-run`で確かめてから、`--dry-run`を外して実行する。

### `atk run-skill`が「報告用UWIのローカル保存を確認できない」で終わる

示されたログの「実行識別子」を控え、`atk run-skill --resume <実行識別子>`を実行する。

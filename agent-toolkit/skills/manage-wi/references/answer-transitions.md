# UWI回答のデータとCLIの仕様

UWIのスレッド保存構造・回答待ちと承認の判定・自動終了仕様・旧scope互換を示す（投稿手順は`agent-toolkit:draft-wi/references/draft-uwi.md`「スレッドでの往復」）。

## スレッド形式の判定と通知

- **回答待ちと未処理投稿**: 直近のエージェントの問い（1件目か聞き直し、`question_type: report`の1件目は除く）の後にユーザー投稿がない状態を「回答待ち」と判定する。
  最後のエージェント投稿より後にユーザー投稿がある状態を「未処理投稿」と判定し、エージェントの返事・聞き直し・終了一言のいずれでも解消する。
- **配達先とWeb Push通知**: 開いているUWIへのユーザー投稿は投入元会話または巡回へ1回届き、終了後投稿は`inbox`へ戻って巡回候補に入る。
  初回の質問・事後承認・聞き直しのうち現在ユーザーの回答を待つエージェントの問いをWeb Push・ブラウザー通知（1件目問いのみ`新規未回答UWI`、他は`UWIに新しい投稿`）で問いごとに1回知らせる。
- **承認と編集境界**: 承認として有効なのは直近の問いより後の最新ユーザー投稿だけである（聞き直し前の旧投稿・取消投稿・回数消費済み`consumed`の`permission_request`は承認にならない）。
  スレッド区切り行（`<!-- atk-uwi-`）の改変や2件目以降の全文編集は破損防止のため拒否され、後続投稿ゼロの`# 報告:`差し替えとユーザー作成質問の初期編集だけが受理される。
- **回答読取と旧形式互換**: `atk wi show <UWI> --section 回答`は時刻付きユーザー投稿を返し、区切り行を持たない旧形式UWIは従来どおり読取・採否でき返事は`## 経過`へ追記される（聞き直し・`--reply`・終了後返信は非対応のため`--note`を使う）。

## 回答の保存・終了

- `source: github-submission`のUWIは「取り込む」回答で同一`github_source`のAWI1件を残して`adopted`、「取り込まない」回答でAWI登録なしに`rejected`へ同時遷移する。
- `--answer-dispositions`は状態変更前に項目ごとの指定を検証して処理結果へ記録する。
  例として`{"20260401-100000-001.md":{"artifact":"docs/design.md「一覧の並び順」"},"20260401-100000-002.md":{"reason":"今回の試行に限る回答"}}`の形を使う。

## 旧scope

`accepted_scopes`には先頭の`agent-toolkit:`を欠く旧形式（例: `process-wi single-lane`、`review-session batch`）も並ぶ。
下のうち1行目は通常、残りはbatchモードに当たる。

```text
agent-toolkit:session-review
agent-toolkit:session-review batch
agent-toolkit:session-review-batch
```

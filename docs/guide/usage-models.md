# 利用枠とモデル

ふだんはエージェントが利用枠の残りを見てモデルの順と待ち方を選ぶため、初期設定のまま使える。

## 利用枠

`atk serve`の「利用枠」か`atk config usage`で、残量とリセットの時刻を見る。
最新の情報を取り直すには`atk config usage --refresh`を実行する。

従量課金の額は推定であり、今週は日曜0時（日本時間）に始まる。
上限に達した作業は、許可した別の接続か次の候補のモデルへ移るか、解除を待って自動で続く。

## リセット権を使う

### Codex

設定画面の「接続・利用枠」にある`codex_auto_reset`を`true`にすると、週の上限に届いた時にリセット権を1回使って作業を続ける。
初期値は`false`で、アカウントごとに決める。
温存した方が得な時は、エージェントが温存を選ぶ。
温存中は`atk config usage`に`Codex リセット権の使用`の行が出る。
温存中の権利も、Codexの画面から自分で使える。

### Claude

[Claudeの利用状況画面](https://claude.ai/settings/usage)で自分でリセット権を使い、その後に`atk config usage --refresh`を実行する。

## 工程別モデル

使うモデルを決めたい時は、`atk serve`の「設定」から「工程別モデル」で工程を開き、試す順に候補を選んで保存する。

| キー | 使う場面 |
| --- | --- |
| `orchestrate_models` | process-loopの進行役 |
| `execute_models` | 実装と修正 |
| `review_models`、`review_fast_models` | レビュー |
| `chores_models`、`chores_fast_models` | 定型の作業と調べ物 |
| `write_models` | 文書の日本語 |

`write_models`のほかは、`claude`と`codex`の候補を1つ以上ずつ入れる。
1台だけの一時指定なら1つでもよい。

端末で設定する時は、次のように実行する。

```sh
atk config set execute_models claude:sonnet/low,codex:astra/medium
```

`claude`・`codex`・`agy`は`<engine>:<model>[/<effort>]`、OpenCodeは`opencode:<provider>/<model>[@<effort>]`の書式で書く。
effortを省くと`medium`になる。

エージェントに任せる状態へ戻すには「入力を空にする」を押して保存するか、`atk config set execute_models --clear`を実行する。
`write_models`のほかは、エージェントも利用枠に合わせて候補を変える。

1回だけモデルを変えたい時は、依頼の中でモデルを指定する。
動いている委譲先のモデルも、依頼している会話で「〜に替えて」と頼むと、作業を引き継いだ新しい委譲先に替わる。
Claude・Codex・Antigravity・OpenCodeの間で替えられる。

## 委譲先を見る

依頼の時に名前（`設計-review`など）を伝えると、`atk agents list`で見分けられる。

## 同時に動かす数

端末ごとに`atk config set agents_concurrency <値>`で上限を決める。
値には`3x`（論理CPU数の3倍）、`12`（12個）、`off`（無制限）などを指定でき、既定は論理CPU数の1.5倍である。

1つの担当が同時に動かせる子は、上限の半分までである。
上限に達した時は、空いた時にエージェントが頼み直す。
Linuxでは、負荷が高い間はprocess-loopの新しい作業の開始が遅くなる（`off`にした場合は遅らせない）。

## コストを集計する

次のコマンドで、トークン・API料金に換算した推定コスト・レビューの回数を週ごとにJSON Linesで出す。

```sh
atk run-script cost-metrics -- --since 2026-10-05 --until 2026-10-19
```

各項目の意味は[週次の費用指標](../development/operations-cost-metrics.md#週次の費用指標cost-metricsの出力)を参照する。

## 困った時

### Claudeの枠が残っているのに、process-loopの新しい作業がClaudeで始まらない

従量課金の週予算がない時は、週の枠が次のリセットまでもつように使う速さを抑えている。
次のリセットまで制限を外すには、`atk config temporary set claude_weekly_reserve off --until <リセットの日時>`を実行する。
日時は`atk config usage`の「Claude · 週 · 全体」の「次回リセット」を、`2030-01-01T12:00:00+09:00`の形で書く。
元の設定に戻すには`atk config temporary clear claude_weekly_reserve`を実行する。

### 選んだモデルが使われない

`atk config usage`の「外れる候補」に理由が出る。

### 端末で開いたCodexが上限で止まった

解除の後に、続きを頼む発話を送る。
委譲先と`atk run-skill`は自動で続く。

### `agy`の候補が使われない

[Antigravity CLI](dotfiles-options.md#antigravity-cli)の認証を済ませる。

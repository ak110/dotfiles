# 設定確認と工程別モデル

[工程別の候補を調べる](#工程別モデル)、[残りの利用枠とリセットを確かめる](#利用枠とリセット設定)、[期間のコストを集計する](#コストとレビュー指標の集計)ためのガイド。
通常は設定を変えず、現在値だけを `atk config show`、既定値と書式を設定画面で確認する。

## 設定確認

初回の導入確認と期待結果は[READMEの導入確認](../../agent-toolkit/README.md#導入確認)を参照。
実行中の委譲先（エージェントが作業を任せた別のエージェント）は、次のコマンドで確認する。

- `atk agents list`: 実行中と保持中の委譲先を一覧する（`--watch`で約2秒ごとに更新）
- `atk agents logs <session-id>`: 委譲先のセッションを要約表示する（`--follow`で追記表示、`--verbose`で全イベント表示）

### コストとレビュー指標の集計

期間を指定すると、保存済みの記録からトークン使用量、API料金換算の推定コスト、レビュー反復回数を週ごとに集計できる（終了を省くと実行時刻まで）。
セッション中の表示を拡張するMods（[導入ガイド](claude-code-features.md#modsでclaude-codeを拡張する)）とは別の機能である。

```sh
atk run-script cost-metrics -- --since 2026-10-05 --until 2026-10-19
```

出力はJSON Linesで、コストは実際の支払額とは異なる推定値である（記録が欠けた週の0は使用量0を意味しない）。
各項目の定義は[operations-cost-metrics.md](../development/operations-cost-metrics.md#週次の費用指標cost-metricsの出力)を参照。

## 工程別モデル

### 候補を上書きする

普段はエージェントが期間配分を見直す。
特定のモデルに限りたいときは、`atk serve`の「設定」→「工程別モデル」で工程を開き、「候補を追加」から試す順に選んで保存する。
執筆以外は同じprivate-notesを使うホストの「共通」欄で、`claude`と`codex`の候補を各1つ以上入れる。
執筆の共通設定と各工程のホスト別の一時指定には、1つの候補だけでもよい。
一覧にない候補も半角カンマ区切りで直接入力できる。

共通設定と一時指定は、エージェントも利用枠の使い方に合わせて確認なしで変える。
ただし執筆（`write_models`）は、基本はユーザーが選んだ値のまま使う。

Claude・Codex・agyは `<engine>:<model>[/<effort>]`、OpenCodeは `opencode:<provider>/<model>[@<effort>]` と書く。
推論強度（effort）を省くと `medium` を使う。
通常の設定と一時指定のどちらも、保存先で非対応と分かった候補があれば、候補列全体を保存せずに使える値を示す。
モデルが未知の場合や一覧を取得できない場合などは、未確認の理由を知らせて入力を受け付ける。
「設定を削除」を押して保存すると、その工程を再び期間配分の判断に任せる。
待機・取り置き・速度は引き続きエージェントが決める。

同じprivate-notesを使う全ホストで実装の候補を変更し、共有設定を解除する例:
`--clear`は変更前の値を復元しない。
以前の候補に戻すには、変更前に`atk config get execute_models`で控えた値を設定し直す。

```sh
atk config set execute_models agy:gemini-helium/medium,claude:sonnet/low,codex:astra/medium
atk config get execute_models
atk config usage
atk config set execute_models --clear
```

設定キーは`orchestrate_models`、`execute_models`、`review_models`、`review_fast_models`、`chores_models`、`chores_fast_models`、`write_models`。
使えない候補は別のモデルに置き換えずに飛ばし、系列名はその系列の最新版に解決する。
すべて使えなければ、執筆を依頼したエージェントが自分で執筆を仕上げる。
ほかの工程は期間配分の判断に戻り、設定画面のその欄に理由が出る。

### 候補の決まり方と確認

期間配分では、工程ごとの既定のモデル系列から、利用許可と製品別の週予算の範囲で候補を選ぶ。
判断が決めるのは候補の並び順とeffortで、判断に載らなかった既定の系列は末尾に補われる。
枠を一時的に使い切った候補は後ろに回し、回復すると再び使う。
期間配分の判断が許可された支払い区分・接続・予算の内側でモデルを変えるときに、ユーザーの承認は求めない。
期間配分の判断は許可や予算を編集せず、許可していない接続・課金を有効にしない。
process-loopがオーケストレーターを自動で選ぶときは、Codexの候補を最後に試す。

現在の各工程の候補と出所は、`atk config usage`（`--json`では`stage_models`）で確認する。
各工程の「新しい作業の起動」は、新しい作業を始める時に次に使う候補で、「外れる候補」は今起動できない候補と理由・見直しの時刻である。
どちらも実際の起動と同じ判定の結果を表示する。
`atk config get execute_model`のように末尾に`s`の付かないキーを指定すると、その工程の現在の候補列を返す（`execute_models`は、保存した上書きだけを返し、未設定なら空になる）。
候補は次の順で決まる。

1. 起動ごとの明示: 環境変数`AGENT_TOOLKIT_CONFIG_<工程のキーの大文字>`（例: `AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL`）を指定した起動では、その候補を使う。
   明示しても利用許可と予算は広がらない
2. 一時指定: `atk config temporary set execute_models agy:gemini-helium/medium`などで設定し、`atk config temporary clear execute_models`で解除する
3. ユーザー設定: 上書きした工程はそのホストで使える候補を指定順に試す。
   執筆の指定候補がすべて使えないときは、期間配分や初回候補に移らず、元のエージェントが下書きを仕上げる
4. 期間配分の判断: 利用許可を変えた後の判断がある工程では、その判断の候補のうち許可内のものを使う。
   判断に載らなかった既定の系列（下の表の初回候補の既定値）は、既定の順とeffortで末尾に補う
5. 初回候補: 判断がまだない工程、利用許可を変えて判断が古くなった工程、判断の候補がすべて許可外の工程では、初回候補を使う。
   初回候補に無い既定の系列も、同じく末尾に補う

レビュー（`review_model`・`review_fast_model`）、軽い雑務（`chores_fast_model`）、執筆（`write_model`）では、4と5の候補に残る`agy:gemini-4-hydrogen`を、同じeffortの`agy:gemini-helium`として扱う。
Hydrogenを使い続けるには、`atk config set review_models agy:gemini-4-hydrogen/medium`のように、1から3のどれかで指定する。

特定のモデルを使わせたいときは、委譲の依頼でそのモデルを指定する（手順は[ユーザー指定による上書き](../../agent-toolkit/skills/delegate/SKILL.md#ユーザー指定による上書き)を参照）。

初回候補は、以前に`atk config set`で保存した工程別の候補列（共有設定を含む）があればそれを参考値とし、なければ次の値を使う。
保存値は最初の期間配分の見直し（移行）の時に一度だけ読み、以後に設定ファイルの値が変わっても初回候補は変わらない。
保存値に無い既定の系列は、起動時に既定の順で末尾に補う。
既定の先頭は、オーケストレーター（`orchestrate_model`）と定型作業（`chores_model`）ではClaude、執筆（`write_model`）ではagy、ほかの工程ではCodexである。
agyのClaude系（`claude-opus-5-5`・`claude-sonnet-5-5`）は、Claude・Codex・agyのGemini系の枠が尽きた時にも起動できるよう、同じ工程の末尾に置いている。

| 工程のキー | 初回候補 |
| --- | --- |
| `orchestrate_model` | `claude:opus[1m]/medium,codex:astra/high` |
| `execute_model` | `codex:astra/medium,claude:opus[1m]/medium,agy:gemini-4-neon/medium,agy:claude-opus-5-5/medium` |
| `review_model` | `codex:astra/medium,claude:sonnet[1m]/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/medium` |
| `review_fast_model` | `codex:luna/medium,claude:haiku/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/low` |
| `chores_model` | `claude:sonnet[1m]/low,codex:astra/medium,agy:gemini-4-neon/medium,agy:gemini-helium/medium,agy:claude-sonnet-5-5/low` |
| `chores_fast_model` | `codex:luna/medium,agy:gemini-helium/medium,claude:haiku/low,agy:claude-sonnet-5-5/low` |
| `write_model` | `agy:gemini-4-neon/medium,agy:gemini-helium/medium,claude:opus[1m]/medium,codex:astra/medium` |

- 工程とキーの対応: 実装・修正には`execute_model`を使う（全体の対応は[モデル設定](../../agent-toolkit/skills/delegate/references/model-settings.md)を参照）
- 日本語の文章: `write_models`の候補を、規範・開発文書・作業依頼（AWI）・質問や報告（UWI）・PR・MR・イシュー・Releaseの日本語本文や、README・利用ガイドの日本語の節の起草・改稿に使う（タイトルのみ・誤字や数語の訂正・表やコード例のみ・コメントは自動利用の対象外）。
  メールなど対象外の文章では、`write_models`の候補を使うようユーザーが指定したときだけ使う。
  執筆候補がすべて使えないときは依頼元が仕上げる。
  依頼元が意図や根拠と照合してから必要な文章チェックとレビューへ進む
- `agy`（Antigravity CLI）を使う前提: `agy`を導入して認証（GoogleアカウントまたはGemini APIキー）を済ませ、PATHから呼べるようにする。
  見つからなければ次の候補へ進む（改変しない`agy`のsubagent・headless利用は[Antigravityの追加規約](https://antigravity.google/terms)の6条が認めていることを2026年12月1日に確認）
- OpenCodeを使う前提: 導入とprovider定義は[OpenCodeの委譲先](dotfiles-settings.md#opencodeの委譲先)を参照

### agyでGemini APIを使う

1. [Google Developer Program](https://developers.google.com/profile/help/faq)の特典を有効にし、請求先に適用する。
2. その請求先を[前払い（Prepay）](https://aistudio.google.com/docs/billing)にして少額（最低5ドル）を入金し、自動チャージを無効にする。
   後払いや請求書払いのキーは登録しない。
   `atk`は請求方式を判別できないため、実費が上限なく発生する。
3. その請求先のプロジェクトでAI Studioのキーを作り、1つの環境だけで、設定画面の「接続・資格情報」にある`gemini_credits_api_key`へ登録する。
   登録を前払いの条件への同意とみなし、特典を使い始める。
4. 残高が尽きて止まったら入金する。
   残高不足で止まってから6時間以内に利用を再開する。

登録すると、サブスクリプションの枠が尽きたGemini系の委譲は特典で起動する。
特典が尽きると前払い残高が減る。
残高が尽きる直前の約10分間は、同時に1担当までの利用で残高を超えることがあり、超過分は次の入金から差し引かれる。

従量課金は別のキーを`gemini_payg_api_key`に登録し、`gemini_payg_weekly_budget_usd`で週予算を指定する（既定は0、無制限は`unlimited`）。
同じ請求先の複数端末では`gemini_payg_account`に同じ名前を設定し、使用額を合算して1つの週予算と比べる。
特典と前払い分は週予算に含めない。
旧 `gemini_api_key` は次にatkが設定を読むときに特典用の `gemini_credits_api_key` へ移る。
すでに特典用の値があればそれを保ち、旧キーだけを削除する。
画面を使わない場合は `atk config set gemini_credits_api_key <値>` で登録し、`atk config set gemini_credits_api_key --clear` で解除する。
コマンド履歴に値を残さない場合は設定画面を使う。
設定画面と `atk config get` は値を `[REDACTED]` と表示する。
保存値は設定ファイルに平文では書かず、他のホストとは共有しない。
特典用も従量課金用も、利用をやめるには該当するキーの欄を空にして保存する。
モデルの単価や`agy`の使用量を確認できないときは、従量課金を使わず、利用枠画面の週予算欄に理由を表示する。
今週の`agy`の記録に該当する応答がないだけのときは、使用額0と同じため理由を表示しない。
通常のサブスクリプションはそのまま使える。

### 以前の工程別モデル設定からの移行

工程別モデルの7キー（`orchestrate_model`・`execute_model`・`review_model`・`review_fast_model`・`chores_model`・`chores_fast_model`・`write_model`）は設定項目ではなくなった。
`atk config set`・`atk config temporary set`で指定すると、変更せずに終了コード2で確認先を案内する。
設定するには旧キーの末尾に`s`を付ける（例: `execute_models`）。

保存済みの候補列は消さなくてよい。
移行の時に初回候補として一度だけ読み、判断ができた工程の候補には影響しない。
以前の一時指定に単数形のキーが残っていても、候補には使わない。

### 推論強度（effort）の調整

通常の委譲先は、同じセッションの次turnからeffortを1段ずつ変えられる（`orchestrate`・対話中のメイン・軽量起動は対象外）。

```sh
atk agents effort up
atk agents effort down <子のsession_id>
```

対象IDを省くと自身、指定すると自身または直接の子が対象になる。
自身を変更した後は現在turn終了後に1回再開し、モデルと保存設定は変えない。

コストは1回のトークン量ではなく、再試行・修正も含む総量で比べる。
成果を確かめる手段を先に用意し、推論不足なら同じセッションで1段上げる。
`high` を超える前にモデルを上げ、低いeffortから試す（[判断の背景](https://claude.dev/blog/which-claude-model-should-you-build-with)）。
入力不足・早期返却・停滞では先に原因を直す。
別モデルへの[助言の経路](../development/design-delegation.md)はClaude CodeのadvisorやUltracodeとは別である。

### 利用枠とリセット設定

`atk config usage`で、Claude・Codex・agyの残量・回復時刻・最終観測、Codexのreset在庫、製品ごとの上限の方針（上限での待機と手動利用の取り置き）を確認できる。
agyは系統（`Claude and GPT models`・`Gemini Models`）ごとに表示し、残量0%の系統のモデルは解除まで起動の候補から外す。
`--refresh`で最新を取り直し、`--json`で詳細を表示する（取得できない枠は不明とし、取得済みの観測は時刻とともに表示する。追加課金使用額、サブスクリプション使用率、トークン推定API料金は別の値である）。
ブラウザーで確認する手順は[利用枠の画面](claude-code-serve.md#利用枠と従量課金)を参照する。

上限での待機と、ユーザーの手動利用のために委譲で使い残す週の利用枠（取り置き）は、通常はエージェントが期間配分の見直しで製品ごとに決める。
通常の方針と出所（期間配分の判断か初回方針か）は、`atk config usage --json`の`allocation.limits`で確認できる。
`atk config usage`の「上限の方針」には、一時指定を反映した方針とその出所を表示する。
判断がまだない間と、利用許可を変えて判断が古くなった間は、次の初回方針を使う。

| 製品 | 上限での待機 | 手動利用の取り置き |
| --- | --- | --- |
| Claude | 5時間枠と週次の上限では、利用を許可した同じClaudeの別の接続へ移り、移れなければ解除を待つ | 取り置かない（従量課金の週予算がなく、使用率が週の経過の割合を超えている間は、process-loopの新しい作業をClaudeで始めない） |
| Codex | 5時間枠の上限だけ回復を待つ | 取り置かず、適した仕事があれば枯渇まで使う |

- 取り置き: Claudeはサブスクリプションの週の利用枠を取り置かない。
  Claudeの従量課金の週予算が残る環境では、週の利用枠を先に使い切り、見込みでは止めない（止めるのは上限到達だけ）。
  週予算がない環境では、使用率が前回のリセットからの経過の割合を超えている間（リセットまでもたない見込みの間）、process-loopの新しい作業をClaudeで始めない。
  工程の次の候補（Codex・agy）が使えればそちらで起動し、なければ使用率が経過の割合に並ぶまで後回しにする。
  止める新しい作業は、オーケストレーターが始める起動だけである。
  対話から頼んだ作業、後任、レーンの担当などが自分の作業のために起動するレビュー・調査・検証、理由を添えて着手済みの作業を仕上げる起動は止めない。
  5時間枠の有無、APIクレジットの設定、期間配分の方針はこの判定を変えない。
  急ぎの不良の修正には`atk config temporary set claude_weekly_reserve off --until <次回リセット>`で次回リセットまで外せる。
  Codexは週次の使用率が「100 − 取り置き」に達したときに、サブスクリプションによる委譲の新規起動を止め、次の候補へ進み、既存のセッションの次turnも止める。
  5時間枠はこの判定に含めない。
  Codexの取り置きは週の経過に合わせて直線で減らし、週の90%経過で0にする。
  他のモデル候補と予算内の従量課金による起動は止めない。
  `codex_auto_reset`がONのアカウントでは、方針が取り置きを決めていてもCodexは取り置かず、週次の利用上限まで続けて上限到達時にリセット権を使う。
  ただし、エージェントが温存を選んだ週の期間は使わない（下の「リセット権」）。
  5時間枠の無い契約で、Claudeの見込みによる後回しを外したい場合は、`atk config usage --json`で`metadata.claude.account`を確認する。
  `usage.windows`から同じ`account`で`engine`が`claude`、`window_id`が`weekly_all`か`seven_day`の全体の週の利用枠を選ぶ。
  `resets_at`のUNIX秒を時差付きの日時に変換し、`atk config temporary set claude_weekly_reserve off --until 2030-01-01T12:00:00+09:00`の日時をその時刻に置き換える。
  この期限は他の一時指定の期限とは別で、互いに変わらない（`atk config temporary show --json`では`claude_weekly_reserve_until`）。
  `atk config temporary show --json`の`effective.claude_weekly_reserve`が`off`、`atk config usage --json`の`claude_weekly_quota_guard.enabled`が`false`になったことを確かめる。
  残りの枠を使うよう指示されたときは、エージェントも同じ操作で次回リセットまで外し、作業が終わったら戻して報告する。
  `atk config temporary clear claude_weekly_reserve`か期限の到来で通常の判断に戻す。
  契約上の上限や課金の許可は変わらない
- 上限での待機と自動再開: 方針の待機の範囲（待たない・5時間枠の上限だけ待つ・すべての上限で待つ）に入る上限では、`agents_server`の委譲先と`atk run-skill`が待機理由と予定時刻を表示し、解除後に同じセッションで再開する。
  方針の判断が待つと決めた上限では、従量課金などの別の接続が許可されていても移らない。
  判断がない間のClaudeは、許可済みの別の接続（週予算の内の従量課金を含む）があれば先に使い、なければ待つ。
  範囲の外の上限では待たず、別の接続か次の候補で続ける（どちらを先に試すかも方針が決める）。
  次の候補へ移る委譲先は、前の担当を止めてから、それまでの作業を後任が引き継ぐ。
  Claudeは、続けられる接続も候補もなければ解除を待つ。
  `atk run-skill`のCodexは、範囲の外の上限では失敗で終わる。
  ユーザーが起動したClaude CodeのセッションもFunction hooks有効時は自動再開する（[Remote Control](https://code.claude.com/docs/en/remote-control)接続中も同様。待機中は起動したままにする）
- リセット権: Claudeのリセット権は自動では使わず、[Claudeの利用状況画面](https://claude.ai/settings/usage)で確認して手動で使い、使用後に`atk config usage --refresh`で取り直す（Fable限定などの対象を他モデルや別枠へ読み替えない）。
  Codexのリセット権はアカウント別の設定`codex_auto_reset`（初期値`false`）をONにすると、週次の利用上限に届いたときに1回自動で使い、回復後に委譲を続ける（在庫がないときは上限での待機の方針に従う）。
  上限に届いた時に使うか温存するかは、エージェントが期間配分の見直しで決める。
  使っても次の無料の回復（定期回復と全体リセットの早い方）までに進められる作業が小さく、権利を後の機会に回せる時は温存する。
  全体リセットは、OpenAIが選んだアカウントの利用枠を一斉に戻すリセットで、在庫に入らず行使も要らず、いつ来るかは事前に分からない。
  その見込みは[LunarWerxのCodex Reset API](https://codex.lunarwerx.com/api)の予測を参考にする。
  温存中に週の上限に届くと、委譲はCodexを起動せずにClaudeなど次の候補へ進む（上限での待機の方針が週の上限を待つ場合は解除を待つ）。
  温存は、週の期間の始め直し（定期回復、全体リセット、権利の使用）、温存をやめる見直し、アカウントの切り替えで解ける。
  温存中の権利は、ユーザーがCodexの画面から自分で使える。
  温存中かは`atk config usage`で確認でき、温存中だけ`Codex リセット権の使用`の行が出る。
  温存はホストごとに保存され、同じアカウントを使う別のホストでは、そのホストの見直しが判断する。
  別のホストは、そのホストの見直しが温存を保存するまでは、上限に届くと権利を使う。
  週の期間ごとの最初の判断と、温存するかどうかを変えた判断は、判断とは別のセッションの確認担当が確かめる
- 旧設定: `claude_worker_quota_guard`、`claude_worker_quota_margin_percent`、`claude_usage_limit_wait` と、対応する `codex_` の各キーは廃止した。
  保存値・一時指定・環境変数を読み込まず、`atk config set` と `atk config temporary set` は終了コード2を返す

### アカウント別の設定と主な設定キー

利用枠に関わる主な設定キーは次のとおりである（上限での待機と取り置きは通常は[期間配分の方針](#利用枠とリセット設定)で決まる）。

| キー | 内容 |
| --- | --- |
| `codex_auto_reset` | 初期値`false`（アカウント別）。ONのアカウントではCodexの週の利用枠を取り置かず、週次の利用上限に届いたときにリセット権を1回自動で使う（エージェントが温存を選んだ週の期間を除く。在庫が0・未取得でもONを保存できる） |
| `claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`・`gemini_payg_weekly_budget_usd` | 製品ごとの従量課金API（`payg`）の週次上限（USD）。初期値`0`（不使用）。正の数値または`unlimited`を指定。同じ従量課金アカウント名の端末は1つの値を共有する |
| `account_settings` | アカウント別設定を持つ共有表。直接書かず、設定画面か`atk config set`（Codexのリセット権の自動使用は`--account`付き、同じ従量課金アカウント名の週次上限は`--account`なし）で変更する |
| `claude_code_mode` | 初期値`true`。対話Claude CodeでCode Modeを有効にするか（仕事環境で無効にする場合は`false`） |

#### アカウント別設定の変更方法

Codexのリセット権の自動使用（`codex_auto_reset`）は、アカウントごとに設定する。
`atk serve`の設定画面で「利用枠」から対象のアカウントを選んで設定・変更・削除する。
CLIでは`--account`にアカウントか`current`（直近に観測したアカウント）を指定し、既定値に戻すには`--clear`を付ける。

```bash
atk config set --account current codex_auto_reset true
atk config set --account current codex_auto_reset --clear
```

- 優先順位: 環境変数（`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`）＞一時指定＞アカウント別の値＞既定値
- 実効値の確認: `atk config get`と`atk config show`は直近に観測したアカウントの実効値を表示する。
  `atk config show`は、Codexの委譲を最後に起動したときの速度・時刻・理由・出所を標準エラーへ表示する（詳細は[Codexの起動速度](#codexの起動速度)）

### Codexの起動速度

[Codex利用ガイドの起動速度](codex-guide.md#委譲の起動速度)を参照する。

### 補足・設定共有と旧設定の移行

- 設定の共有: 同じprivate-notesを同期する環境では、Code Modeなどの共有キーとアカウント別設定を共有する（ファイルの場所と共有キーは`atk config show`の標準エラーで確認）。
  特定ホストだけ変える場合は`atk config temporary`か環境変数を使い、`set`後に上書き元の案内が出たらその上書きを解除して`get`で確かめる
- 旧設定からの移行: アカウントを識別した時に端末や共有設定の`codex_auto_reset`をアカウント行へ自動移行する。
  廃止された`usage_auto_allocation`や未知キーは読み込み時に無視する（環境変数で指定している場合は解除する。詳細は[未知の設定キーと重複保存の扱い](claude-code-settings.md#未知の設定キーと重複保存の扱い)）

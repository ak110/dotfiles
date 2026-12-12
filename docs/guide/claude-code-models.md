# 設定確認と工程別モデル設定

委譲先や費用の確認方法、工程ごとのモデル・エンジン順の設定、利用枠とアカウント別設定の操作をまとめる。
各設定キーの既定値と書式は`atk serve`の「設定」画面で、現在の実効値は`atk config show`で確認できる。

## 設定確認

初回の導入確認と期待結果は[READMEの導入確認](../../agent-toolkit/README.md#導入確認)を参照。
実行中の委譲先（エージェントが作業を任せた別のエージェント）は、次のコマンドで確認する。

- `atk agents list`: 実行中と保持中の委譲先を一覧する（`--watch`で約2秒ごとに更新）
- `atk agents logs <session-id>`: 委譲先の会話を要約表示する（`--follow`で追記表示、`--verbose`で全イベント表示）

### 費用とレビュー指標の集計

期間を指定すると、保存済みの記録からトークン使用量、API料金換算の推定費用、レビュー反復回数を週ごとに集計できる（終了を省くと実行時刻まで）。
会話中の表示を拡張するMods（[導入ガイド](claude-code-features.md#modsでclaude-codeを拡張する)）とは別の機能である。

```sh
atk run-script cost-metrics -- --since 2026-10-05 --until 2026-10-19
```

出力はJSON Linesで、費用は実際の支払額とは異なる推定値である（記録が欠けた週の0は使用量0を意味しない）。
各項目の定義は[operations-cost-metrics.md](../development/operations-cost-metrics.md#週次の費用指標cost-metricsの出力)を参照。

## 工程別モデル設定

### モデル候補の設定と既定値

エージェントが工程ごとに使うモデルは`atk config`で設定する。
各キーにはモデル候補をカンマ区切りで並べ、先頭から順に試して起動できない場合は次の候補へ進む。
利用許可を変えていない期間配分の判断にその工程の候補があれば、判断の候補をこの設定より優先する。
確実に特定の候補を使うときは、[一時指定](#一時指定通常設定の上書き)で指定する。
`atk config show`は通信せずに現在値を一覧表示する（各キーの用途と形式は`atk serve`の「設定」→「工程別モデル」でも確認できる）。

```bash
atk config show
atk config set review_model agy:gemini-4-argon/medium
atk config set chores_model opencode:local/Qwen/Qwen3.8-27B@thinking,claude:sonnet/medium
```

エージェントは、モデル・接続設定と一時指定をユーザーの指示があるときだけ書き換える。
対話中のClaude Codeでは実行の直前に確認を出す。
確認を出せないprocess-loopの担当とCodexは「モデル・接続設定の変更を許可するか」という質問のUWIを出す。
「許可する」と答えると、エージェントはUWIに書かれたとおりのコマンドだけを実行できる。

未設定の環境では、次の順で候補を試す（以前に保存した候補列は初期値が変わっても上書きしない）。

| 工程キー | 既定の候補列 |
| --- | --- |
| `orchestrate_model` | `claude:opus[1m]/medium,codex:sol/high` |
| `execute_model` | `claude:opus[1m]/medium,agy:gemini-4-neon/medium,codex:sol/medium` |
| `review_model` | `codex:sol/medium,claude:sonnet[1m]/medium,agy:gemini-4-neon/medium` |
| `review_fast_model` | `codex:luna/medium,claude:haiku/medium,agy:gemini-4-hydrogen/medium` |
| `chores_model` | `codex:sol/medium,agy:gemini-4-neon/medium,claude:sonnet[1m]/low` |
| `chores_fast_model` | `codex:luna/medium,agy:gemini-4-hydrogen/medium,claude:haiku/low` |
| `write_model` | `agy:gemini-4-neon/medium` |

- 工程とキーの対応: 実装・修正には`execute_model`を使う（全体の対応は[モデル設定](../../agent-toolkit/skills/delegate/references/model-settings.md)、ユーザーが候補を直接指定する手順は[ユーザー指定による上書き](../../agent-toolkit/skills/delegate/SKILL.md#ユーザー指定による上書き)を参照）
- 執筆モデル（`write_model`）: PR・MR・イシュー・Releaseの日本語本文や、README・利用ガイドで日本語の節を追加・改稿するときに下書きの書き直しに使う（タイトルのみ・誤字訂正・表やコード例のみ・コメントは自動利用の対象外）。
  執筆モデルが使えないときは下書きのまま文章チェックとレビューへ進む
- `agy`（Antigravity CLI）を使う前提: `agy`を導入して認証（GoogleアカウントまたはGemini APIキー）を済ませ、PATHから呼べるようにする。
  見つからなければ次の候補へ進む（改変しない`agy`のsubagent・headless利用は[Antigravityの追加規約](https://antigravity.google/terms)の6条が認めていることを2026年12月1日に確認）
- OpenCodeを使う前提: 導入とprovider定義は[OpenCodeの委譲先](dotfiles-settings.md#opencodeの委譲先)を参照

現在の`atk`が管理するAPI接続には、Google Cloudの付与クレジットだけを使うものはない。
付与分だけを使う目的でGemini APIキーを登録したり、入金したりする必要はない。
すでに利用を許可している`agy`のサブスクリプション接続は、そのまま使える。

### エンジン順の一括切替

`atk config engine-order <名前>`は、`write_model`を除く6工程について、agy・Codex・Claudeの優先順を一括で切り替える。
各`*_model`に定義したモデル名とeffortを保ったまま並び替え、新しいエンジン順に含まれていて現在値にないエンジンは既定値（`MODEL_DEFAULTS`）から補う（`orchestrate_model`は`agy`を補わない）。
引数を省くか`show`を指定すると保存せずに結果を確認でき、`atk serve`の「設定」→「工程別モデル」でも変更前後を比べて適用できる。

普段は`codex-balanced`（初期値と同じ）を使い、Claudeやagyの利用枠の偏りに合わせて他を選ぶ（配置の理由は[Antigravityの設計記録](../development/design-agents-server-antigravity.md)を参照）。
`execute`は次のレーンから、`orchestrate`は担当が起動し直したときから有効になる。

| エンジン順 | execute | orchestrate | chores・chores_fast | review・review_fast |
| --- | --- | --- | --- | --- |
| `codex-primary` | Codex→Claude→agy | Codex→Claude | Codex→Claude→agy | Codex→Claude→agy |
| `codex-near-primary` | Codex→Claude→agy | Codex→Claude | Codex→Claude→agy | Codex→Claude→agy |
| `codex-balanced`（初期値と同じ） | Claude→agy→Codex | Claude→Codex | Codex→agy→Claude | Codex→Claude→agy |
| `claude-balanced` | Claude→Codex→agy | Claude→Codex | Claude→Codex→agy | Codex→Claude→agy |
| `claude-primary` | Claude→Codex→agy | Claude→Codex | Claude→Codex→agy | Claude→Codex→agy |

### 一時指定と推論強度（effort）の調整

#### 一時指定（通常設定の上書き）

通常設定を保ったまま一時的にモデル候補を上書きしたいときは、`atk config temporary`を使う（モデルIDはホストが受理するものを指定する）。

```sh
atk config temporary set execute_model 'codex:MODEL_ID/high,claude:MODEL_ID/low' --until 2027-01-01T00:00:00+09:00
atk config temporary show
atk config temporary clear
```

- `--until`を省くと明示解除まで有効になり、期限は上書き全体へ適用する（未指定キーは通常設定を使う）
- 期限後はその時点の最新の通常設定へ戻る。
  環境変数（`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`）は一時指定より優先する
- 特定モデルだけを使う場合は、一時指定の候補を1つにする。
  一時指定と環境変数は期間配分の判断より優先し、通常設定は判断がない工程だけに使う（判断の候補は`atk serve`の利用枠画面か`atk config usage --json`で確認できる）。
  実行中turnは強制終了せず、新規起動・継続の境界で適用する

#### 推論強度（effort）の調整と選び方

通常の委譲先は、同じ会話の次turnからeffortを1段ずつ変えられる（`orchestrate`・対話中のメイン・軽量起動は対象外）。

```sh
atk agents effort up
atk agents effort down <子のsession_id>
```

対象IDを省くと自身、指定すると自身または直接の子が対象になる。
自身を変更した後は現在turn終了後に1回再開し、モデルと保存設定は変えない。

モデルとeffortの費用は1回のトークン量ではなく、再試行・修正を含めて作業が完成するまでの総量で比べる。
推論量の不足を示す根拠があるときは、次の順に試す（出典: [Which Claude model should you build with?](https://claude.dev/blog/which-claude-model-should-you-build-with)）。
早期返却・停滞・入力不足の場合はeffortを上げず原因を直して続ける。

1. 委譲先が自分で成果を確かめられる手段（テスト・ビルドなど）が用意されているか確認する
2. `atk agents effort up <子のsession_id>`で同じ会話のeffortを1段上げる
3. `high`を超える前に1つ上のモデルへ移り、下のモデルより低いeffortから試す

なお、Claude Codeの[advisor](https://code.claude.com/docs/en/advisor)（全会話を読む別モデル相談）や[Ultracode](https://code.claude.com/docs/en/model-config#adjust-effort-level)（動的ワークフロー設定）とは別に、agent-toolkitには委譲先が会話の抜粋だけで委譲元へ助言を求める仕組みがある（設定不要で対象組み合わせで自動有効。詳細は[助言の経路の設計](../development/design-delegation.md)を参照）。

### 利用枠とリセット設定

`atk config usage`で、Claude・Codex・agyの残量・回復時刻・最終観測、Codexのreset在庫、Claudeのペース保護状態を確認できる。
agyは系統（`Claude and GPT models`・`Gemini Models`）ごとに表示し、残量0%の系統のモデルは解除まで起動の候補から外す。
`--refresh`で最新を取り直し、`--json`で詳細を表示する（取得できない枠は不明とし、取得済みの観測は時刻とともに表示する。追加課金使用額、サブスクリプション使用率、トークン推定API料金は別の値である）。
`atk serve`の利用枠画面では裏で自動再取得され、前回取得できた値は表示に残り、取得できない状態が続いたら「再取得」で取り直せる。

- 週次のペース保護（Claude）: 窓の開始からの平均消費ペースから見込み使用率が閾値を超えたとき、Claudeのサブスクリプション委譲の新規起動を抑止し、次の候補へ進む（5時間枠では止めない）。
  `atk config usage`の「週次のペース保護」で確認でき、急ぐ場合は理由を添えてエージェントへ依頼すると1回だけ保護を通さずに起動を試せる（プロバイダーの利用上限自体は変わらない）
- 週次枠の取り置き（Codex）: 週次使用率が契約プランの閾値に達すると、サブスクリプションのCodex委譲の新規起動と既存会話の次turnを止める（[週次枠の取り置き](codex-guide.md#週次枠の取り置き)）。
  他のモデル候補と予算内の従量課金による起動は止めない。
  `codex_auto_reset`がONのアカウントでは取り置きを無効扱いとし、週次の利用上限まで続けて上限到達時にリセット権を使う
- 利用上限時の待機と自動再開: 初期設定では5時間枠の解除を待つ。
  待機中は`agents_server`の委譲先と`atk run-skill`が待機理由と予定時刻を表示し、解除後に同じ会話で再開する。
  ユーザーが起動したClaude Code会話もFunction hooks有効時は自動再開する（[Remote Control](https://code.claude.com/docs/en/remote-control)接続中も同様。待機中は起動したままにする）
- リセット権: Claudeのリセット権は自動では使わず、[Claudeの利用状況画面](https://claude.ai/settings/usage)で確認して手動で使い、使用後に`atk config usage --refresh`で取り直す（Fable限定などの対象を他モデルや別枠へ読み替えない）。
  Codexのリセット権はアカウント別の設定`codex_auto_reset`（初期値`false`）をONにすると、取り置きを無効扱いにして週次の利用上限に届いたときに1回自動で使い、回復後に委譲を続ける（在庫がないときは`codex_usage_limit_wait`に従う）

### アカウント別の設定と主な設定キー

利用枠や待機に関わる主な設定キーは次のとおりである。

| キー | 内容 |
| --- | --- |
| `claude_worker_quota_guard` | 初期値`true`（アカウント別）。Claude週次枠の見込み使用率が閾値（`100 - claude_worker_quota_margin_percent`、初期値90%）を超えた時または上限到達時に、Claudeサブスクリプション委譲の新規起動を止めるか |
| `claude_worker_quota_margin_percent` | 初期値`10`（アカウント別）。Claude週次ペース保護の余裕幅（%、0以上100未満）。週の経過に合わせて直線で減らし、週の90%経過で0（閾値100%）にする（週の半ばでは約44%残る） |
| `codex_worker_quota_guard` | 初期値`true`（アカウント別）。Codex週次枠が取り置き閾値に達したときに、Codexサブスクリプション委譲の新規起動と次turnを止めるか |
| `codex_worker_quota_margin_percent` | 初期値空欄（アカウント別）。Codex取り置き閾値を100から差し引く幅（%）。空欄時はプラン既定値（promax 95%、Pro 200 87.5%、Pro 100 75%、その他50%）を使い、週の経過に合わせて減らす |
| `claude_subscription_permitted`・`codex_subscription_permitted` | 初期値`inherit`（アカウント別）。`inherit`は使う。`false`にすると、接続の設定によらずサブスクリプションで新規起動・再開しない |
| `claude_credits_permitted`・`codex_credits_permitted` | 初期値`inherit`（アカウント別）。`inherit`は、移行時（最初の配分の見直し）にそのアカウントで`claude_credits_env`・`codex_credits_provider`を設定済みだった場合だけ使う。移行後に設定した接続や識別できないアカウントでは使わないため、使うときは`true`にする |
| `codex_auto_reset` | 初期値`false`（アカウント別）。ONのアカウントでは週次枠の取り置きを無効扱いとし、週次の利用上限に届いたときにリセット権を1回自動で使う（在庫が0・未取得でもONを保存できる） |
| `claude_usage_limit_wait`・`codex_usage_limit_wait` | 利用上限到達時の待機範囲（アカウント別）。`five-hour`（初期値）は5時間枠のみ、`always`は週次枠も待機、`never`は待たずに次の候補へ進む。Codexでは、サブスクリプションで起動する新規の委譲は、待たない種類の上限到達を観測済みならCodexを起動せずに次の候補へ進む（`codex_auto_reset`がONで在庫のあるリセット権で回復できる週次枠は除く。詳細は[Codexガイド](codex-guide.md#週次枠の取り置き)） |
| `claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd` | 製品ごとの従量課金API（`payg`）の週次上限（USD）。初期値`0`（不使用）。正の数値または`unlimited`を指定 |
| `account_settings` | アカウント別設定を持つ共有表。直接書かず`atk config set --account`または利用枠画面から変更する |
| `claude_code_mode` | 初期値`true`。対話Claude CodeでCode Modeを有効にするか（仕事環境で無効にする場合は`false`） |

#### アカウント別設定の変更方法

次の11キーはアカウントごとの値だけを持ち、端末の値としては保存しない（`--account`なしの`atk config set`は拒否される）。

- Claudeアカウントの利用許可: `claude_subscription_permitted`、`claude_credits_permitted`
- Claudeアカウントの保護・待機: `claude_worker_quota_guard`、`claude_worker_quota_margin_percent`、`claude_usage_limit_wait`
- Codexアカウントの利用許可: `codex_subscription_permitted`、`codex_credits_permitted`
- Codexアカウントの取り置き・待機: `codex_worker_quota_guard`、`codex_worker_quota_margin_percent`、`codex_auto_reset`、`codex_usage_limit_wait`

変更は`atk serve`の利用枠画面（アカウント節の「アカウントの設定」。設定画面には出ない）またはCLIで行う。
利用枠画面の余裕幅（`*_worker_quota_margin_percent`）の行は同じ製品の週次枠の保護を有効で保存している間だけ出る。
CLIでは保護が無効の間も余裕幅を設定できる。
アカウントの値を消して既定値に従わせる操作は、CLIの`--clear`で行う（利用枠画面にはない）。

```bash
atk config set --account current claude_worker_quota_margin_percent 15
atk config set --account claude:<識別子> claude_usage_limit_wait always
atk config set --account current claude_worker_quota_margin_percent --clear
```

- 優先順位: 環境変数（`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`）＞一時指定＞アカウント別の値＞既定値
- 実効値の確認: `atk config get`と`atk config show`は直近に観測したアカウントの実効値を表示する。
  `atk config show`は、Codexの委譲を最後に起動したときの速度・時刻・理由・出所を標準エラーへ表示し、利用枠画面のCodexの「アカウントの設定」にも表示する（詳細は[Codexの起動速度](#codexの起動速度)）

### Codexの起動速度

Codexのfast mode（高速の処理）を使うかは設定で決めず、エージェントが期間配分の見直しで工程・モデルごとに決める。
ふだんは上乗せの費用ほど速くならないため通常の速度を使い、費用に見合う納期の短縮がある場合だけ有料のfast modeを選ぶ。
配分がその工程・モデルの速度を決めていない間は、次の初回判断を使う。

- ChatGPT Business・Teamのサブスクリプション接続で、fast modeが通常と同じ料金になる提供期間（日本時間の2027年1月1日0時まで）の間はfast modeを使う。
- 提供期間の終了後、対象外の契約・接続（API接続、他のプラン）、契約を確認できない場合は通常の速度を使う。

`atk config show`と利用枠画面では、同じ料金で使えたfast modeだけを「高速・同額期間」と表示する。
期間配分が選んだfast modeは「高速（期間配分の判断）」と表示し、同額とは示さない。

旧設定キー`codex_fast_mode`は廃止した。
保存済みの値（`auto`・`true`・`false`のどれでも）と環境変数`AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE`は読み込み時に無視し、速度にも編集欄にも反映しない。
`atk config set`・`get`・`temporary set`で指定すると、変更できないキーとして拒否する。
共有設定やアカウント行に残った値は消さなくても動作に影響しない。

### 補足・設定共有と旧設定の移行

- 設定の共有: 同じprivate-notesを同期する環境では、工程別モデルとアカウント別設定を共有する（ファイルの場所と共有キーは`atk config show`の標準エラーで確認）。
  特定ホストだけ変える場合は`atk config temporary`か環境変数を使い、`set`後に上書き元の案内が出たらその上書きを解除して`get`で確かめる
- 旧設定からの移行: 以前に端末の`config.json`や共有の`atk-config.json`へ保存したアカウント別キーの値は直接参照せず、利用枠観測でアカウントを識別した時にアカウント行へ自動移行する（識別できず移せない端末値は利用枠画面に表示）。
  廃止された`usage_auto_allocation`や未知キーは読み込み時に無視する（環境変数で指定している場合は解除する。詳細は[未知の設定キーと重複保存の扱い](claude-code-settings.md#未知の設定キーと重複保存の扱い)）

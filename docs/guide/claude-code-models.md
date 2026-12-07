# 設定確認と工程別モデル設定

各キーの既定値と書式は、`atk serve`の「設定」から確認できる。

## 設定確認

初回の確認コマンドと期待結果は[READMEの導入確認](../../agent-toolkit/README.md#導入確認)を参照。

委譲先（エージェントが作業を任せた別のエージェント）の状態は次のコマンドで確認する。

- `atk agents list`: 実行中と保持中の委譲先を一覧する。
  `--watch`で約2秒ごとに更新する
- `atk agents logs <session-id>`: 委譲先の会話を要約して表示する。
  `--follow`で追記分を表示し続け、`--verbose`で全イベントを表示する

### 費用とレビュー指標の集計

会話中の表示を拡張するModsの始め方は[導入ガイド](claude-code-features.md#modsでclaude-codeを拡張する)を参照。
Modsの画面表示と、ここで説明する保存記録からの費用集計は別の機能である。

期間を指定して、トークン使用量、API料金換算の推定費用、レビューの反復回数を週ごとに集計できる。
終了を省くと実行時刻までを集計する。

```sh
atk run-script cost-metrics -- --since 2026-10-05 --until 2026-10-19
```

出力はJSON Linesで、費用は実際の支払額とは異なる推定値である。
記録が欠けた週の0は使用量0を意味しない。
各出力項目の定義は[operations-cost-metrics.md](../development/operations-cost-metrics.md#週次の費用指標cost-metricsの出力)を参照。

## 工程別モデル設定

### 利用枠とリセット設定

利用枠は画面の裏で取り直す。
前回取得できた値は表示に残り、取得できない状態が続いたら「再取得」で取り直せる。

`atk config usage`はClaudeとCodexの残量・回復時刻・最終観測、Codexのresetの在庫、Claudeの委譲の保護の状態を表示する。
`--refresh`で利用枠を取り直し、`--json`で詳細を表示する。
取得できない枠は不明とし、取得済みの観測は時刻とともに表示する。
追加課金の使用額、サブスクリプションの使用率、トークンから推定したAPI料金は別の値である。

利用枠の稼働時間の観測は常に行う。
リセット権は自動では使わない。
Codexは週次の使用率が契約プランの閾値に届くと、サブスクリプションを使うCodexの委譲を新規に起動しない（[週次枠の取り置き](codex-guide.md#週次枠の取り置き)）。
工程別設定の他の候補と予算内の従量課金による起動は止めない。
Claudeのリセット権は、[Claudeの利用状況画面](https://claude.ai/settings/usage) で確かめて手動で使う。
使った後は `atk config usage --refresh` で残量を取り直す。
Fable限定などの対象を、他モデルや別の枠の回復へ読み替えない。

### モデル候補の保存

エージェントが作業の工程ごとに使うモデルを`atk config`で設定する。
各キーには候補をカンマ区切りで並べ、保存した順に試す。
起動できない場合は次の候補へ進む。

キーの用途・初期値・形式は「設定」の「工程別モデル」で確認する。
OpenCodeの導入とprovider定義は[README](dotfiles-settings.md#opencodeの委譲先)を参照。

`agy`を委譲先に使うには、`agy`を導入して認証（Googleアカウントでのログインか、Gemini APIキー）を済ませ、起動元のPATHから呼べるようにする。
委譲では`agy`をそのまま起動し、認証方式は`agy`に設定したものを使う。
`agy`が見つからない場合は次の候補へ進む。
改変しない`agy`を別のエージェントからsubagentとして呼ぶ使い方とheadless利用は、[Antigravityの追加規約](https://antigravity.google/terms)の6条が認めている（2026年12月1日に確認）。

```bash
atk config show
atk config set review_model agy:gemini-4-argon/medium
atk config set chores_model opencode:local/Qwen/Qwen3.8-27B@thinking,claude:sonnet/medium
```

`atk config show`は通信をせず、現在値を一覧する。
設定ファイルにある知らないキー（廃止したキーを含む）は、読み込み時に無視する。
このホストのCodexのアカウントの `codex_fast_mode` が `auto` の場合、`atk config show` はこのホストでの最後の委譲起動時の速度、時刻、理由、判定の出所を標準エラーに表示する。
記録がなければその旨を表示する。
`atk serve` の利用枠画面は、Codexのアカウントの設定の `codex_fast_mode` の行に、最後の委譲起動時の速度と判定の出所を表示する。
自動判定の再試行と直前の結果の再利用は[Codex fast modeの設計](../development/design-agents-server-start.md#codexの起動速度)を参照。
`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`の環境変数を設定すると保存値より優先する。
保存済みのモデル候補は初期値を変えても書き換えない。
以前の設定キー`usage_auto_allocation`は使われないため、環境変数で指定している場合は解除する。

一時指定は通常設定に1つの上書きを重ねる。
次は書式例であり、モデルIDは使用するホストが受理するものを指定する。

```sh
atk config temporary set execute_model 'codex:MODEL_ID/high,claude:MODEL_ID/low' --until 2027-01-01T00:00:00+09:00
atk config temporary show
atk config temporary clear
```

期限を省略すると明示解除まで有効になる。
期限は上書き全体へ適用し、指定のないキーは通常設定を使う。
期限後はその時点の最新の通常設定へ戻り、一時指定前の値を書き戻さない。
環境変数による明示指定は一時指定より優先する。
特定モデルだけを使う場合は候補を1つにする。
実行中turnは強制終了せず、新規起動・継続の境界で適用する。

通常の委譲先は、同じ会話の次turnからeffortを1段ずつ調整できる。

```sh
atk agents effort up
atk agents effort down <子のsession_id>
```

対象IDの省略時は自身、指定時は自身または直接の子を対象にする。
自身を変更した後は現在turnの終了後に1回再開する。
実行中turnは中断せず、モデルと保存設定を維持する。
orchestrate、対話中のメインと軽量起動は対象外である。

モデルと推論強度（effort）は、同程度の作業が完成するまでの再試行・修正・委譲も含めて比較する。
1回のトークン量や時間当たりの利用枠消費だけでは、完成までの費用は分からない。
まず既存の工程別設定で役割に合うモデルを選び、低いeffortと高いeffortのどちらも無条件に省費用とは考えない。

推論量の不足を示す具体的な根拠があるときは、次の順に試す。
早期返却・停滞・入力不足には原因を直して同じeffortで続ける。

1. 委譲先が自分の成果を確かめられる手段（テスト、ビルドなど）が作業に用意されているかを確かめる。
2. `atk agents effort up <子のsession_id>`で同じ会話のeffortを1段上げる。
3. 上のモデルへ移る。
   移った先では、下のモデルで使っていた値より低いeffortから始める。

`high`を超えるeffortへ上げる前に、1つ上のモデルを低いeffortで試して比べる。
順番の出典は[Which Claude model should you build with?](https://claude.dev/blog/which-claude-model-should-you-build-with)である。

Claude Codeの[advisor](https://code.claude.com/docs/en/advisor)は、全会話を読む別モデルへの追加相談で、呼び出すたびにそのモデルの使用量が加わる。
[Ultracode](https://code.claude.com/docs/en/model-config#adjust-effort-level)は動的なワークフローを構成する設定で、effortとは別の機能である。
追加する場合は、既存の委譲・独立コンテキストレビューと役割が重ならないか、相談や作業構成にかかる費用を含めて比較する。

agent-toolkitには、advisorとは別に、委譲先が自分を起動した委譲元へ助言を求める仕組みがある。
委譲元は委譲先の会話の抜粋だけを読んで助言を返すため、会話全体を読むadvisorより追加の使用量が小さく、Codexなどの委譲先でも使える。
設定は不要で、対象になる組み合わせ（[助言の経路の設計](../development/design-delegation.md)を参照）では自動で有効になる。

実装・修正の委譲には `execute_model` を使う（工程とモデル設定のキーの対応は[モデル設定](../../agent-toolkit/skills/delegate/references/model-settings.md)にある）。
`write_model` の既定値は `agy:gemini-4-neon/medium` で、設定済みの値があればそちらを使う。
PR・MR・イシュー・Releaseの日本語本文を作成・編集するときは、下書きを執筆モデルで書き直す。
READMEや利用ガイドなどで日本語の節を追加するか、節単位以上で改稿するときも同様である。
タイトルだけの作成・編集、誤字や数語の訂正、表やコード例だけの変更は対象にしない。
執筆モデルが使えないときは、下書きのまま、既存の文章チェックと文面に応じたレビューへ進む。
コメントなど対象外の文面では、これまでどおりユーザーが執筆モデルを指定した場合だけ使う。
設定した候補を使う場合と、[ユーザーが候補を直接指定する場合](../../agent-toolkit/skills/delegate/SKILL.md#ユーザー指定による上書き)は別の手順である。

`atk config engine-order <名前>`は`write_model`を除く6工程について、各工程でagy・Codex・Claudeをどの順に使うか（エンジン順）を一括で切り替える。
各`*_model`に定義したモデル名とeffortは保ったまま候補の並び順を入れ替え、新しいエンジン順に含まれていて現在値に無いエンジンがあれば既定値（`MODEL_DEFAULTS`）から補う（`orchestrate_model`は`agy`を補わない）。
引数を省くか`show`を指定すると、各エンジン順の並び替え結果を保存せずに表示する。
`atk serve`の設定画面の「工程別モデル」でも、各エンジン順を開くと、工程ごとに今と適用後の候補の並びを見比べて適用できる（変更が入る工程に印が付く）。

普段は`codex-balanced`（初期値と同じ）を使い、Claudeやagyの利用枠の偏りに合わせて他のエンジン順を選ぶ。
`codex-balanced`はオーケストレーターの判断（`orchestrate`）と実装（`execute`）ではClaudeを先頭に、レビュー（`review`・`review_fast`）と雑務（`chores`・`chores_fast`）ではCodexを先頭に置く。
この配置の理由は[接続とモデルの方針](../development/concepts-connections.md#工程別モデル設定とエンジン順の考え方)にある。
`execute`は次のレーンから、`orchestrate`は担当が起動し直した時から有効である。

| エンジン順 | execute | orchestrate | chores・chores_fast | review・review_fast |
| --- | --- | --- | --- | --- |
| `codex-primary` | Codex→Claude→agy | Codex→Claude | Codex→Claude→agy | Codex→Claude→agy |
| `codex-near-primary` | Codex→Claude→agy | Codex→Claude | Codex→Claude→agy | Codex→Claude→agy |
| `codex-balanced`（初期値と同じ） | Claude→agy→Codex | Claude→Codex | Codex→agy→Claude | Codex→Claude→agy |
| `claude-balanced` | Claude→Codex→agy | Claude→Codex | Claude→Codex→agy | Codex→Claude→agy |
| `claude-primary` | Claude→Codex→agy | Claude→Codex | Claude→Codex→agy | Claude→Codex→agy |

その他の主な設定は次のとおりである。

| キー | 内容 |
| --- | --- |
| `codex_fast_mode` | 初期値は`auto`（アカウントごとの設定）。対象契約のサブスクリプション接続で、追加料金なしの提供期間中だけfast modeを使う。`true`は常に有効、`false`は常に無効 |
| `claude_worker_quota_guard` | 初期値は`true`（アカウントごとの設定）。Claudeの週次枠の見込み使用率が閾値（100から`claude_worker_quota_margin_percent`を引いた値。初期値では90%）を超えた時、または上限に達した時に、Claudeのサブスクリプション委譲の新規起動を止めるか。5時間枠では止めない。`false`にするとペース保護を無効化する |
| `claude_worker_quota_margin_percent` | 初期値は`10`（アカウントごとの設定）。週次枠のペース保護の余裕幅（%）。0以上100未満の数値で、`20`なら週の始めは見込み使用率が80%を超えた時に止める。リセットまでに枠を使い切れるよう、余裕幅は週の経過に合わせて直線で減らし、週の90%が過ぎると0（閾値100%）にする。週の半ばでは約44%を残す |
| `codex_worker_quota_guard` | 初期値は`true`（アカウントごとの設定）。Codexの週次枠の使用率が取り置きの閾値に達した時に、Codexのサブスクリプション委譲の新規起動と既存の会話の新しいturnを止めるか。`false`にすると取り置きを無効化する |
| `codex_worker_quota_margin_percent` | 初期値は空欄（アカウントごとの設定）。取り置きの閾値を100から差し引く幅（%）。空欄ならプランごとの値（promaxで95%、Pro 200で87.5%、Pro 100で75%、それ以外は50%）を使い、`10`なら週の始めは使用率が90%に達した時に止める。どちらの幅も`claude_worker_quota_margin_percent`と同じく週の経過に合わせて減らす |
| `claude_usage_limit_wait`・`codex_usage_limit_wait` | 利用上限に達した時に解除を待つ範囲（アカウントごとの設定）。`five-hour`（初期値）は5時間枠だけ、`always`は週次枠なども待ち、`never`は待たずに次の候補へ進む |
| `claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd` | 製品ごとの従量課金API（`payg`）の週次上限（USD）。初期値は`0`（従量課金を使わない）。正の数値または`unlimited`を指定し、その製品の使用額だけと比べる |
| `account_settings` | 利用枠の設定をアカウントごとに持つ表（共有設定）。直接は書かず、`atk config set --account`か利用枠画面の「アカウントの設定」で変える |
| `claude_code_mode` | 初期値は`true`。対話Claude CodeでCode Modeを有効にするか。仕事環境で無効にする場合は`false`を設定する |

次の設定は、アカウントごとの値だけを持ち、端末の値として保存しない。
Claudeのアカウントは`claude_worker_quota_guard`・`claude_worker_quota_margin_percent`・`claude_usage_limit_wait`である。
Codexのアカウントは`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・`codex_usage_limit_wait`・`codex_fast_mode`である。
`atk serve`の利用枠画面では、アカウントごとの節の「アカウントの設定」で、設定画面と同じく設定ごとにキーと現在の値を1行で表示する。
行を開くと値の出所（アカウント別の値・既定値）と入力欄が出て、保存と、アカウント別の値の消去ができる。
設定画面にはこれらの行を出さない。
`atk config set --account current <キー> <値>`でも、このホストで直近に観測したアカウントの値を共有設定へ書ける。
`--account <claude|codex>:<識別子>`でも指定でき、`--clear`でそのアカウントの値を消して既定値へ戻す。
`--account`を付けない`atk config set <キー> <値>`は、端末の値として保存できないため拒否する。
`atk config get`と`atk config show`は、このホストで直近に観測したアカウントの実効値を示す。
アカウントの値が無い時と、アカウントを識別できない時は既定値を使う。
環境変数と一時指定は、アカウントの値より優先する。

以前に端末の保存値（`config.json`）や共有設定（`atk-config.json`）へ保存したこれらのキーの値は、値の解決に使わない。
利用枠を観測してアカウントを識別した時に、その値をアカウントの行へ移す（行に値があれば行の値を保つ）。
共有設定の値は、表にある同じ製品の全てのアカウントの行と、このホストのアカウントの行へ移してから共有設定から消す。
アカウントを識別できず移せない端末の値は、利用枠画面に移していない値として表示する。

週次枠の保護は、窓の開始からの平均の消費の速さで判定する。
`atk config usage` の「週次のペース保護」で、閾値・見込み・抑止の状態を確認できる。
抑止した時は次の候補を試す。
急ぐ場合は、理由を添えてエージェントに依頼すると、1回だけペース保護を通さずに起動を試せる。
プロバイダーの利用上限は変わらない。

未設定の環境では、次の順で候補を試す。

- orchestrate: `claude:opus[1m]/medium,codex:sol/high`
- execute: `claude:opus[1m]/medium,agy:gemini-4-neon/medium,codex:sol/medium`
- review: `codex:sol/medium,claude:sonnet[1m]/medium,agy:gemini-4-neon/medium`
- review_fast: `codex:luna/medium,claude:haiku/medium,agy:gemini-4-hydrogen/medium`
- chores: `codex:sol/medium,agy:gemini-4-neon/medium,claude:sonnet[1m]/low`
- chores_fast: `codex:luna/medium,agy:gemini-4-hydrogen/medium,claude:haiku/low`

以前に保存した候補列はそのまま使う。

同じprivate-notesを同期する環境では、工程別モデル、アカウントごとの設定、リセット設定を共有する。
リセット設定は一時指定・環境変数ではなく保存した値を使う。
ファイルの場所と共有設定から解決したキーは`atk config show`の標準エラーで確認できる。
リセット設定以外を特定のホストだけ変える場合は、`atk config temporary`か`AGENT_TOOLKIT_CONFIG_<KEY>`を使う。
共有する値は、安全に確定できる分を起動や保存時に移す。
未知キーや重複保存の扱いは[未知の設定キーと重複保存の扱い](claude-code-settings.md#未知の設定キーと重複保存の扱い)を参照。
`set`で保存済みでも上書き元の案内が出たときは、その設定を解除して`get`で確かめる。

初期設定ではCodexの5時間枠の解除を待つ。
それ以外の枠はCodexの自動リセットを有効にした場合は先に確認し、resetしなければ使用順の残りの接続先や次のモデル候補を使う。
利用上限で待つ間は、`agents_server`の委譲先と`atk run-skill`が解除後に同じ会話で作業を続け、待機理由と予定時刻を表示する。
ユーザーが起動したClaude Codeの会話も、agent-toolkitのFunction hooksを有効にしていれば解除後に自動で再開する。
解除予定が不明な場合も定期的に再確認して再開するため、待機中はClaude Codeを起動したままにする。
[Remote Control](https://code.claude.com/docs/en/remote-control)で接続している間も同じく再開する。

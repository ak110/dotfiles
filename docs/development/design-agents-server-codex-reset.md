# Claude・Codexの委譲に使う利用枠の設計記録

[設計記録の索引](design.md)から参照する、Claudeの週次枠とCodexの週次枠を委譲に使う条件の記録である。

## エンジンごとの利用枠の保護

委譲がユーザーのチャットの利用を妨げないよう、サブスクリプションの利用枠は次の条件で委譲を止める。
片方のエンジンだけに保護がある状態を作らないよう、保護の条件を変える時は両方の行を見比べる。

| エンジン | 止める条件 | 止める範囲 | 判定の実装 |
| --- | --- | --- | --- |
| Claude | `claude_worker_quota_guard`（アカウントごとの設定、既定`true`）が有効で、週次枠のリセット時点の見込み使用率が閾値を超える、または上限到達済み。閾値は100から`claude_worker_quota_margin_percent`（アカウントごとの設定、初期値`10`、0以上100未満）を引いた値で、初期値では90%である。入切と余裕幅は共有設定`account_settings`のアカウントの行だけから引き、行に値が無ければ初期値を使う。5時間枠では止めない。欠落か5分より古い観測があれば、判定前に`refresh_claude`で1回取り直す。期限切れの観測では止めない | サブスクリプションを使う新規の委譲（従量課金2巡目は対象外）。`start`の`claude_quota_override`で1回だけ続行できる | `_common/claude_quota_guard.py`と`_agents_server/manager_start.py`の`_check_claude_quota` |
| Codex | `codex_auto_reset`（アカウントごとの設定、既定`false`）が無効で、`codex_worker_quota_guard`（アカウントごとの設定、既定`true`）が有効、かつ週次の使用率が閾値以上。閾値は`codex_worker_quota_margin_percent`（アカウントごとの設定、初期値は空欄）が空欄なら契約プランの値、数値なら100からその値を引いた値である。入切と幅は共有設定`account_settings`のアカウントの行だけから引き、行に値が無ければ初期値を使う。`codex_auto_reset`が有効なアカウントでは取り置きを無効扱いとし、週次の利用上限に届いた時にリセット権を1回使う | サブスクリプションを使う新規の委譲と、既存の会話の新しいturn（従量課金2巡目は対象外）。実行中のturnは止めない | `_common/codex_reserve.py`と`_agents_server/codex_weekly_reserve.py` |

Codexでは取り置きの有効・無効によらず、サブスクリプションで起動する新規の委譲（取り置きと同じ対象）の前に観測の上限到達も判定する（`codex_reserve.limit_reached`と`codex_weekly_reserve.reached_limit`）。
今のアカウントのCodex全体の窓（週次に限らず、モデル別の枠を除く）のどれかが上限に達し、リセットが未来で、次のどちらにも当たらない時は、Codexの候補を利用枠の理由で外す。
起動直後に`usageLimitExceeded`で失敗する空の会話を作らないためである。

- `codex_usage_limit_wait`が上限の種類（週次を含めば`seven_day`、5時間の窓だけなら`five_hour`）を待つ。
  従来どおり起動し、解除を待って自動で再開する
- リセット権で回復できる（`codex_auto_reset`が有効、上限が週次の窓だけ、リセット権の在庫が0でない）

上限到達の観測が5分より古ければ取り直し、取り直しても古いか上限未満なら起動を試す（リセット予定より早い不定期のリセットを反映するため、外す期限をリセット予定にせず起動のたびに読み直す）。
この判定は取り直しの失敗で直近の観測を使わない点で、下の取り置きの判定と異なる。
上限未満の古い観測は取り直さず、起動の失敗が観測を更新して次の起動で判定する。

Claudeの週次枠は、窓の開始からの平均で予測する。
5時間枠は保護の対象にしない。
上限に達した後は`claude_usage_limit_wait`（既定`five-hour`）で委譲先が解除まで待つ。

Codexの閾値は、ユーザーがチャットに使う分としてpromaxの週次枠の5%に相当する量を残す式から決める（promaxで95%、Pro 200で87.5%、Pro 100で75%）。
`_`区切り末尾が`promax`・`pro`・`prolite`の法人向けプラン名（`self_serve_business_prolite`など）も、対応する個人プランと同じ閾値で扱う。
Plus以下と表に無いプランは式では0%以下になり、委譲を全く使えなくなるため、週次枠の半分を残す50%を下限とする。
プランは`account/rateLimits`の観測の`planType`から決め、設定項目は設けない（2026-12-01にユーザーが決めた方針）。
倍率の出所と取得日は`codex_reserve.py`の冒頭にある。

使用率は記録済みの観測を使い、5分より古いか無い時は起動・継続の前に`account/rateLimits`を取り直す。
取り置きの判定は、取り直しに失敗した時は直近の観測で判定し、観測が無い時だけ起動を許す。
観測の無い初回の起動で常に止まる費用の方が、取り直しの失敗だけで枠を使い果たす危険より大きいためである。

既存の会話の新しいturnは、閾値以上なら送信を受け付けずに理由と次回のリセット時刻を返す。
受け取った指示をリセットまで日単位で保持する仕組みは無く、委譲元が別エンジンへ交代できる方が作業を早く進められるためである。

## Codexのリセット権の自動消費

Codexのアカウント別設定`codex_auto_reset`（`true`/`false`、初期値`false`）がONのアカウントでは、週次枠の取り置き（`codex_worker_quota_guard`による閾値での停止）を無効として扱い、委譲は週次の利用上限まで続ける。
上限に届いた時にリセット権があれば1回使って続け、無ければ従来と同じ利用上限の扱い（`codex_usage_limit_wait`に従い待つか、理由と次回リセット時刻を返して止まる）とする。
OFFのアカウントの取り置きは従来どおりである。
利用枠画面の「アカウントの設定」ではリセット権の在庫が0・未取得でも行が出てONを保存でき、ONのアカウントでは取り置きの2行の現在値を「自動リセットで無効扱い」と示し、開くと保存値と理由を示す。
`atk config usage`も無効扱いと理由を表示し、JSONの`codex_weekly_reserve`に`auto_reset`を含める。

消費を試みる時点は次の3つである。

- 新規起動で、サブスクリプションの利用枠の照会が週次上限（`ordinaryUsageAllowed=false`、5時間枠の上限を除く）を示した時
- 既存の会話の次のturnの前に、直近の観測で週次の使用率が100%の時
- 実行中のturnが週次の利用上限（`usageLimitExceeded`、5時間枠を除く）で止まった時（結果を保留してリセットを試し、回復したら直ちに継続のturnを送る。回復しなければ待つか停止へ戻す）

消費の手順では、`account/read`から`account/rateLimits/read`を取り直し、週次枠がまだ100%の時だけ`account/rateLimitResetCredit/consume`を送る。
消費の後に利用枠を取り直し、週次枠が100%未満かつ`ordinaryUsageAllowed`が`false`でないことで回復を確かめる。
在庫が無い、消費に失敗した、または回復を確認できない時は従来と同じ停止にする。
照会の後にアカウントが切り替わった場合は消費を送らない。

複数端末からの二重消費を防ぐため、撤去前の共有予約（private-notesの`usage_reset_permissions`・`reset_reservations`）は戻さず、`idempotencyKey`を使う。
`idempotencyKey`はアカウントと上限に届いた週次枠の解除時刻（`resetsAt`）からUUIDv5で決める。
同じ枯渇へ複数の端末が消費を送っても同じキーになり、2回目以降はbackendが`alreadyRedeemed`を返して消費しない。
別の端末が先にリセットした後は、直前の取り直しで上限に当たらないため消費を送らず、取り直しと消費の間に先を越された時はbackendが`nothingToReset`を返す。
応答の意味（`reset`・`nothingToReset`・`noCredit`・`alreadyRedeemed`）はCodex 0.174.0の`ConsumeAccountRateLimitResetCreditResponse`のスキーマで確かめた。

新しい実装は永続の状態を持たず、確認中は利用上限の保留だけを使う。

## 撤去と復活の経緯

2026-12-01に`codex_auto_reset`、共有予約`usage_reset_permissions`、およびCodexのクレジット接続（`codex_credits_provider`）をまとめて撤去した。
その時のユーザー発話はクレジットの自動利用の停止だけを求めており、リセット権には触れていなかった（撤去理由はその発話の範囲を広げた読みだった）。
2026-12-03には`--credits`専用の`codex_explicit_credits_provider`を追加した。
2026-12-08のユーザー指示で、`codex_auto_reset`を利用枠画面のアカウント別の設定として戻し、Codexのクレジットも`codex_credits_provider`へ改名して委譲先でClaudeと同じく自動で使うようにした。
上限到達時だけに消費すると取り置きの既定構成で一度も使われないため、同日のユーザー是正で、`codex_auto_reset`がONのアカウントでは取り置きを無効扱いにした。

共有予約`usage_reset_permissions`と旧キー`codex_explicit_credits_provider`は戻さない。
旧世代の`agents_server`から移譲で届く`codex_auto_reset_pending`と、設定ファイルに残る撤去済みのキーは読み捨てる。
`codex-auto-reset`ディレクトリは新しい実装でも使わないが、旧版が状態領域に残した領域を会話のディレクトリと取り違えないよう予約名のまま残す。

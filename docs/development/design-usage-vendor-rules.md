# 製品・席種別の利用枠とリセット権の仕様

[設計記録の索引](design.md)から参照する。
期間配分の見直し担当と実装者が、Codex・Claude・Antigravity（agy）の利用枠、回復、リセット権を誤読しないための記録である。
ベンダーの説明はキャンペーンや契約で変わるため、適用の判断では各アカウントの実際の表示を優先する。
各アカウントの実契約（席種、在庫、期限）はこの記録では確認していない。

## 出典と確認日

| 出典 | 確認日 | この記録で使う内容 |
| --- | --- | --- |
| [Codex App Server](https://developers.openai.com/codex/app-server/) | 2026-12-12 | 実験的な応答フィールドの要求方法、利用枠の取得と省略可能なクレジット情報 |
| [個人向けクレジット](https://help.openai.com/en/articles/12642688-using-credits-for-flexible-usage-in-chatgpt-personal-plans) | 2026-12-12 | 同梱分の後の自動消費と自動購入の違い |
| [Businessの支出管理](https://help.openai.com/en/articles/20001155-managing-credits-and-spend-controls-in-chatgpt-business) | 2026-12-12 | 席の同梱分とユーザーごとのクレジット消費上限 |
| [How resets work in Codex](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex) | 2026-12-14（ページの表示は「7日前に更新」） | 定期の回復、保存型・自動・有料のリセット、行使の条件、期限、リセットによる期間の始め直し、行使後の全体リセットで権利が戻らないこと |
| [LunarWerx Codex Reset API](https://codex.lunarwerx.com/api) | 2026-12-14 | 全体リセットの記録と予測（OpenAIと無関係の第三者。予告を確率に織り込み、権利の配布も記録に含む） |
| [Claude Fable models on your plan](https://support.claude.com/en/articles/15424964-claude-fable-models-on-your-plan) | 2026-12-12（ページの日付は2026-11-09） | 席種ごとのFableの消費先 |
| [Claude Fable 5.2 launch offers](https://support.claude.com/en/articles/17506494-claude-fable-5-2-launch-offers) | 2026-12-12（ページの表示は「今週更新」） | Fable限定のリセット権が戻す範囲、席種ごとの本数と期限 |

## Codex

### 同梱分の後の課金

`account/read`と`account/rateLimits/read`は認証先と残量を別々に返す。
Codex 0.177.3の`codex app-server generate-json-schema`と`--experimental`を付けた出力を比較した。
`GetAccountResponse`の`workspaceRouting.chatgptAccountId`は後者だけにあるため、起動と観測の初期化で`capabilities.experimentalApi`を指定する。
メールアドレスや`userId`だけではワークスペースを特定できない。
利用枠側の`accountId`も省略可能なので、認証先との照合ができなければ、残量をその接続の課金停止の根拠にしない。

`credits`は現在の残高の情報で、残高ゼロは自動購入や追加消費を止める設定ではない。
`ordinaryUsageAllowed`は同梱分の利用可否であり、追加消費の停止を示さない。
一方、`individualLimit`はそのユーザーの消費上限を表す。
期限内のクレジット上限が明示的に0なら、同梱分を超えてクレジットは使えない。
自動リロードを使わない運用では、同じアカウントの新しい観測で通常利用可、有限のクレジットが残高0で利用不可、支出制限の拒否なしなら、支出上限の記録がなくてもサブスクを使う。
`account/rateLimits/read`は同じアカウントでも残高を`null`と`"0"`で不規則に返すため、残高を欠いた観測では、同じアカウントで`hasCredits=False`・`unlimited=False`が続く間は直前に確かめた残高（`balance_confirmed`）を使う。
自動リロードを使わない運用では残高は購入でしか増えず、購入すれば`hasCredits`か残高の値が変わるため、許可の範囲は広がらない。
これは自動購入が無効だという推定ではなく、ユーザーが指定した運用である。
追加の支払いを許可するものではない。
それ以外で上限や課金先が不明なら、禁止した区分に移る可能性のある接続を外し、ほかの許可された候補を試す。

### 回復と在庫

| 事象 | ベンダーの説明 | atkの扱い |
| --- | --- | --- |
| 定期の回復 | 5時間・週の窓ごとに定期に回復する | 取り直した窓の`usedPercent`と`resetsAt`を最新値として使う |
| 自動（全体）のリセット | 選ばれたアカウントと枠へ直接適用され、在庫に入らず、行使も要らない。新しい期間が始まると次回の回復時刻も置き換わる | 上限待ちの会話は、鮮度の上限（5分）ごとに利用枠だけを照会し、週と5時間の両窓で使用率が100%未満かつ解除予定が未来で、通常利用の拒否も支出制限への到達もなければ待機を解く。権利は使わない（`codex_reset.py`の`recheck_usage_limit_wait`） |
| 保存型のリセット権の付与 | 受け取っただけでは利用枠は回復しない。期限までに使う時機をユーザーが選ぶ | 在庫の数と、権利ごとの種類・識別子・期限を期間配分の観測に記録する。応答に在庫が無ければ0ではなく未取得（null）とし、対象窓は応答に無いため未取得とする（`codex_providers.py`の`reset_inventory`） |
| 保存型のリセット権の行使 | 対象の窓の残量を100%まで戻し、既に残量が100%の窓は再開しない。少なくとも1つの対象窓を戻した時だけ使用済みになる。戻した窓の期間は行使の時点から始め直しになり、行使の直後に全体リセットが来ても使った権利は戻らない。5時間の枠だけを戻し週の期間を再開しない場合がある。画面からの行使は対象窓の残りが80%未満の時に限り、desktopでアシスタントに使わせる設定は5時間か週の残りが10%以下の時に限る | 自動で行使するのは`codex_auto_reset`を許可したアカウントだけで、App Serverの消費RPCを週次枠の使用率が100%の時だけ送る。RPCがdesktopの条件や5時間枠だけの行使に対応するかは確認できていないため、5時間枠だけの枯渇では送らない。冪等キーはアカウントと枯渇した週窓の`resetsAt`を時間単位に丸めた値から作り（観測ごとの1秒ほどの揺れを吸収する）、同じ枯渇へ複数の端末が送っても消費は1回になる（丸めの境界をまたぐ揺れを除く）。再開は下記の再照会で決める。期間配分の見直しが温存を選んだ週の期間では送らない（[温存](design-agents-server-codex-reset.md#温存)） |
| 期限 | 保存型は口座や案内に示された日時に失効する。自動リセットには期限が無い | 使用できる権利のうち期限の早いものから使い、期限の分からない権利は最後にする。期限切れと種類の違う権利は使わない |

保存型の行使後は同じアカウントの同じ週窓（`codex:primary`か`codex:secondary`）を再照会する。
週窓が欠けた場合や、週窓または取得した他の窓の使用率が100%なら再開しない。
5時間窓の欠測だけでは再開を妨げない。
通常は`ordinaryUsageAllowed`が`false`でなければよいが、消費の応答が失われた場合や結果が不明な場合は明示的な`true`を要する。
詳しくは[自動消費](design-agents-server-codex-reset.md#codexのリセット権の自動消費)を参照。

## Claude

| 席種・事象 | ベンダーの説明 | atkの扱い |
| --- | --- | --- |
| Max・Ultra・Team premium・Enterprise（席課金）premium | Fableは共通の週枠から消費し、週枠の50%までに制限される。週枠を超えて使えるわけではない | Fableの窓は共通の週枠の内数として表示し、起動の判定は共通の週枠で行う。Fableの窓を独立した追加の資源として数えない |
| Pro・Team standard | Fableは利用枠に含まれず、初めからクレジットで請求される | サブスクリプションの残量では賄えない。クレジットの許可と残高の範囲で扱う |
| Enterprise（席課金）standard | 組織が利用クレジットを有効にした時だけ、クレジットで請求される | 同上 |
| 従量課金のEnterprise・Claude API | プランの利用枠ではなくAPI料金で請求される | 従量課金の週予算で扱う |
| Fable限定のリセット権 | 週枠はFableで使った分だけが戻り、他のモデルの使用分は残る。5時間枠がある場合は他モデルの分を含めて全体が戻る。上限は上がらない。例: 週枠80%のうちFableが50%なら、行使後は30%。Settings > Usageの「Limit resets」から上限到達前にも使える。premium席などの権利は2027-03-08 23:59 PTに失効する | atkは行使しない。ユーザーがClaudeの利用状況画面で使い、atkは`atk config usage --refresh`で取り直した値で週枠と5時間枠を置き換える |

## Antigravity（agy）

| 事象 | atkの扱い |
| --- | --- |
| モデル系統ごとの短時間枠 | 観測した系統の窓を、その系統の観測だけで置き換える。Claude・GPT系とGemini系を一緒に枯渇扱いしない |
| 枠の観測が無い系統 | 未取得として扱い、枯渇の根拠にしない |
| 予定より前の回復 | 枯渇の観測が鮮度の上限より古ければ起動前に取り直し、最新の観測で判定する |

agyの枠は`/usage`の観測に基づき、ベンダーの公開資料による系統の定義は確認していない。

## 検証

次の試験がこの記録の対応を固定する。
課金、認証、実在庫の消費は伴わず、既存のRPCの代役を使う。

- Codexの付与・早期回復・行使・5時間枠のみの枯渇・2端末の同時消費・期限と種類・応答の喪失: `_agents_server/codex_auto_reset_test.py`、`_agents_server/codex_allocation_test.py`
- Fable限定権の再観測と共通週枠の内数の表示: `_atk/usage_refresh_test.py`の`test_fable_limited_right_is_reobserved_inside_the_shared_weekly_window`
- agyの系統別の更新と未取得の区別: `_agents_server/antigravity_quota_test.py`

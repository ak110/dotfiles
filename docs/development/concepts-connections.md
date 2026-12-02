# 方針・意向: 委譲と接続・利用上限

委譲の分担と入力は[委譲の記録](concepts-delegation.md)を参照する。

## 委譲全般と利用上限

実際の別主体への委譲は、Claude Code・Codexとも`agents_server`を標準とし、メインが工程遷移と同一threadの継続を自ら制御する。
操作と終了観測の説明自体は、通常起動の許可条件を追加しない。
調整専任の中間層を置かず、実際の別主体による独立検証とモデル使い分けを維持する目的は、2026年9月のユーザー指示による。
両ホストの標準手段は、2026年10月28日のユーザー指示で`agents_server`へそろえた。

工程別モデル設定の指定が一時的に利用できない場合、設定値は書き換えずセッション内の起動時指定だけで代替する。
設定はユーザー単位の単一値を全セッションが共有し、書き換えが並行セッションへ波及するためである。

- Claude CodeのWeekly limitと5時間の利用上限で拒否された場合は、解除まで待って同じClaudeで作業を続け、Codexなど別の候補へ切り替えない
  （2026年10月4日、ユーザー指示。待てば確実に解除されるため、切替で作業の文脈を失う方が損失が大きい）。
  対象は`agents_server`、メインのセッション、`atk wi process-loop`の可用性判定、`atk run-skill`の本作業であり、`overage`、他の429、529、認証・権限の失敗は従来の切替のままとする。
  Claude統括CLIは同じengine内の利用可能な代替接続を先に試し、代替がない場合にこの待機を適用する（2026年11月4日、resume時に上限中の方式をスキップするユーザー指示）。
  待機は回数と総時間で打ち切らない。
  agents_serverの委譲先は、明示的なモデル切替と工程別モデル設定変更後の利用上限拒否では、前任の記録を新しい会話へ渡して切り替える（2026年11月11日、ユーザー指示）。
  設定不変時の待機・接続切替と、統括CLIのモデルは保つ。

- Claude・Codexの接続は、サブスクリプション（`subscription`）、有限のAPIクレジット（`credits`）、従量課金API（`payg`）の3種別とする。
  役割別×エンジン別の4つの使用順キー（`claude_*_connections`・`codex_*_connections`）は2026年11月30日のユーザー判断で廃止した。
  代わりに固定の接続順（Claudeの委譲先は`credits,subscription[,payg]`、統括は`subscription[,payg]`）と、従量課金の週次上限を使う。
  週次上限は2026年12月1日のユーザー要望で製品別の`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`（既定`0`、数値のUSDか`unlimited`）に分け、それぞれの製品の使用額だけと比べる。
  全環境で初期値のままだったため、旧キー`payg_weekly_budget_usd`からの移行処理は持たない（同日のユーザー指示）。
  Codexは2026年12月1日の本人の指示でクレジットの接続を使わず、委譲先・統括とも`subscription[,payg]`とする。
  統括のうち`cli_model`（`atk wi process-loop`の統括CLI）は、従量課金の週次予算が`unlimited`か残額が週次予算の半分以上の間は最初から`payg`を先頭にしてサブスクリプションの消費を抑える（2026年12月2日、ユーザー発話）。
  残額が半分を下回った時と、それ以外の統括（`orchestrate_model`）では`subscription`を先頭にし、週次枠の使用率が90%以上にひっ迫した時と上限到達時だけ予算内の`payg`へ切り替える（2026年11月30日、ユーザー回答）。
  `cli_model`以外の全工程（委譲先と`orchestrate_model`）では、どのモデル候補もサブスクリプション（Claude委譲先は`credits`と`subscription`、agyは自身の認証）で起動できない時だけ、2巡目として予算内の`payg`を使う（2026年12月2日、ユーザー発話）。
  実行中の委譲先が待たない利用上限で拒否された時も、他候補が1巡目で起動できる間は同じ会話のまま`payg`へ移らず引き継ぎを案内し、どの候補も起動できない時だけ`payg`へ移る（同日、ユーザー発話）。
  週次予算の使用額は、既存の`session_cost`と`model_pricing`を使って`payg`接続セッションの推定USDを月曜0:00 JST起点で合算する。
  委譲先の固定順は、失効する前払いのクレジットを先に使い、サブスクリプションを次に使う順とする。
  継続・再開する会話は、Claude統括CLIの利用上限時の切替を除き保持した接続を使い、その種別が現在の使用順に含まれない場合に次の継続で使用順の先頭の利用可能な候補へ移す。
  `credits`の残高不足の観測から1時間は、新規の委譲先で`credits`を使用順の後ろへ回し、観測は永続化しない（ユーザー要件。APIクレジットは月1回の付与などで外部から回復するため）。
  Claudeは利用上限で`subscription`から移した委譲先を、使用順で`subscription`が現在の種別より前にあれば、上限の解除予定時刻の後に始まる最初のturnで同じ会話を`subscription`へ戻す（2026年10月18日、ユーザー指示）。
  Codexは新規の会話だけを使用順の先頭から評価し、移った会話は移行先を維持する（2026年10月9日、ユーザー指示。既存API会話を維持する理由はキャッシュ効率）。
  切替の事実とprovider名を委譲元の応答・通知・公開状態や継続指示へ加えない（同日、ユーザー指示。委譲先の混乱を避けるため）。
  エンドユーザー向けの説明と条件ごとの設定例は`docs/guide/claude-code-connections.md`「接続の使い分け」にあり、`atk config --help`からその節のURLを案内する（2026年10月29日、ユーザー指示）。
- Claude週次枠のペース保護は、端末ごとの設定`claude_worker_quota_guard`（初期値`true`）が有効な環境で働き、新規のClaudeサブスク委譲を、対話セッションを含めて一律に警告付きで抑制する（2026年11月30日、ユーザー回答。端末ごとの入切は2026年12月2日、ユーザー発話。週次枠が十分余るホストで無効化できるようにするため）。
  抑制するのは、Claudeの週次全体枠の残り時間ペースでの見込み使用率が90%を超えた時、または到達済み（`reached`）の時である（10%のマージンを置き、リセット直前の100%付近で止まらないようにするため。2026年12月2日、ユーザー発話）。
  リセット予定時刻を過ぎた観測では止めず、古い観測は取り直してから判定する。
  エージェントが急ぎのバグ修正などで続行すべきと判断できる余地を残すため、`start`の`claude_quota_override`（理由文字列）で1回だけ回避できる。
- 対話Claude CodeのCode Modeは共有設定`claude_code_mode`（既定`true`）で制御し、仕事環境など従量課金APIを使う環境では`false`にして無効化できる。
  `payg`接続での`process-loop`起動時は自動で無効にする（2026年11月30日、ユーザー要望）。
- 接続先・資格情報・従量課金の週次予算・Claude週次ペース保護の入切は、private-notesで共有せずホストごとの設定に置く。
  対象は`claude_credits_env`・`claude_payg_env`・`weekly_research_x_env`・`codex_payg_provider`・`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`・`claude_worker_quota_guard`である。
  別のアカウントのサブスクリプションで動かすホストへ同じAPIキーや接続先・保護設定が適用されることを避けるためである（2026年12月1日・12月2日、ユーザー指示）。
  atk serveの利用枠の画面は、表示しているホストから見えるアカウントだけを示す。

## 工程別モデル設定とエンジン順の考え方

- agyは5時間枠で週次枠を持たないため、まずagyの5時間枠を使い切る方向で`execute`・`chores`・`chores_fast`の先頭に置き、溢れた分をCodexへ、さらに溢れた分をClaudeへ回す。
  `review`・`review_fast`はClaudeを先頭に置き、次にagy、最後にCodexを置く。
  この配置を持つ`codex-balanced`を新しい初期値と同じにする（2026年12月2日、ユーザー発話）。
- `execute_model`は3エンジンとも`medium`、軽い工程（`review_fast`・`chores_fast`）のagy候補は`gemini-4-hydrogen`を使う（同日、ユーザー発話）。
- 画面で見るprocess-loopの統括（`cli_model`）はできるだけClaudeで動かす。
  CodexのUIを避けたいことが、`cli_model`を`orchestrate_model`（process-loop以外の統括と`atk run-skill`）から分けた理由である（2026年11月28日、ユーザー回答）。
  `cli_model`と`orchestrate_model`はagyを候補へ補わず、ClaudeとCodexの2エンジン順のまま扱う（2026年12月2日、ユーザー発話）。
- 他の4つのエンジン順（`codex-primary`・`codex-near-primary`・`claude-balanced`・`claude-primary`）は従来の先頭エンジンとClaude・Codexの相対順を保ち、`execute`・`review`・`review_fast`・`chores`・`chores_fast`の3番目に`agy`を置く。
- エンジン順（`atk config engine-order`）の適用は各`*_model`に定義されたモデル名とeffortを保ったまま、エンジンの並び順を入れ替え、現在値に無いエンジンがあれば既定値から補う（2026年11月30日、ユーザー回答。補完は2026年12月2日、ユーザー発話）。
- 利用上限後の再開は、起動形態ごとに扱う。
  解除待ちのagents_serverの委譲先と背景wait・定期再確認は保持する。
  初期の候補は委譲でCodexが先、統括でClaude Codeが先（2026年11月23日、ユーザー指示）。
  初期の待機設定ではCodexの5時間枠の解除を待ち、週次枠などは使えるreset許可で消費しなければ次の候補へ進む。
  利用枠の観測値は候補順に影響させない
- 端末で`codex`を直接起動した対話画面は、利用上限の解除後に自動再開しない。
  外部からの`codex queue`は画面を閉じた会話も無人で再開させ、送信側が画面の終了を判別できないためである（2026年10月24日の実機観測、[design-agents-runtime-handoff-resume.md](design-agents-runtime-handoff-resume.md)）。
  解除後は発話で続ける
- 使用順は先頭から評価し、認証が未設定の種別は除く。
  使える接続が1〜2種しかない環境でも同じ使用順のまま設定済みの接続だけを使うためである
- Codexの`subscription`はprovider `openai`をChatGPTログインで使う場合だけを指し、APIキーのアカウントでは候補から除いて`codex_payg_provider`への`openai`の設定を案内する。
  従量課金が明記した役割だけで使われることを、アカウント種別によらず保つためである
- APIクレジットはClaude APIとAgent SDKを対象とし、Claude Codeを対象外とするため、`claude` CLIで起動するClaudeの統括担当（process-loop）は`credits`を除く
- 上限の解除予定時刻は所有MCPサーバーのメモリーだけに置き、解放後の再開は保持した接続を使う

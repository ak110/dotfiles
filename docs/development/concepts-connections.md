# 方針・意向: 委譲と接続・利用上限

委譲の分担と入力は[委譲の記録](concepts-delegation.md)を参照する。

## 委譲全般と利用上限

実際の別主体への委譲は、Claude Code・Codexとも`agents_server`を標準とし、メインが工程遷移と同一threadの継続を自ら制御する。
操作と終了観測の説明自体は、通常起動の許可条件を追加しない。
調整専任の中間層を置かず、実際の別主体による独立検証とモデル使い分けを維持する目的は、2026年9月のユーザーの発話による。
両ホストの標準手段は、2026年10月28日のユーザーの発話で`agents_server`へそろえた。

工程別モデル設定の指定が一時的に利用できない場合、設定値は書き換えずセッション内の起動時指定だけで代替する。
設定はユーザー単位の単一値を全セッションが共有し、書き換えが並行セッションへ波及するためである。

- Claude CodeのWeekly limitと5時間の利用上限で拒否された場合は、解除まで待って同じClaudeで作業を続け、Codexなど別の候補へ切り替えない
  （2026年10月4日、ユーザーの発話。待てば確実に解除されるため、切替で作業の文脈を失う方が損失が大きい）。
  対象は`agents_server`、メインのセッション、`atk wi process-loop`の可用性判定、`atk run-skill`の本作業であり、`overage`、他の429、529、認証・権限の失敗は従来の切替のままとする。
  ClaudeのオーケストレーターCLIは同じengine内の利用可能な代替接続を先に試し、代替がない場合にこの待機を適用する（2026年11月4日、resume時に上限中の方式をスキップするユーザーの要望）。
  待機は回数と総時間で打ち切らない。
  agents_serverの委譲先は、明示的なモデル切替と工程別モデル設定変更後の利用上限拒否では、前任の記録を新しい会話へ渡して切り替える（2026年11月11日、ユーザーの発話）。
  設定不変時の待機・接続切替と、オーケストレーターCLIのモデルは保つ。

- Claude・Codexの接続は、サブスクリプション（`subscription`）、有限のAPIクレジット（`credits`）、従量課金API（`payg`）の3種別とする。
  役割別×エンジン別の4つの使用順キー（`claude_*_connections`・`codex_*_connections`）は2026年11月30日のユーザー判断で廃止した。
  代わりに固定の接続順（Claudeの委譲先は`credits,subscription[,payg]`、オーケストレーターは`subscription[,payg]`）と、従量課金の週次上限を使う。
  週次上限は2026年12月1日のユーザー要望で製品別の`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`（既定`0`、数値のUSDか`unlimited`）に分け、それぞれの製品の使用額だけと比べる。
  全環境で初期値のままだったため、旧キー`payg_weekly_budget_usd`からの移行処理は持たない（同日のユーザーの発話）。
  Codexは2026年12月1日にユーザーが選んだ方針に従い、クレジットの接続は使わず、委譲先・オーケストレーターとも`subscription[,payg]`とする。
  委譲先と`orchestrate_model`の全工程では、どのモデル候補もサブスクリプション（Claude委譲先は`credits`と`subscription`、agyは自身の認証）で起動できない時だけ、2巡目として予算内の`payg`を使う（2026年12月2日、ユーザー発話）。
  実行中の委譲先が待たない利用上限で拒否された時も、他候補が1巡目で起動できる間は同じ会話のまま`payg`へ移らず引き継ぎを案内し、どの候補も起動できない時だけ`payg`へ移る（同日、ユーザー発話）。
  週次予算の使用額は、既存の`session_cost`と`model_pricing`を使って`payg`接続セッションの推定USDを月曜0:00 JST起点で合算する。
  委譲先の固定順は、失効する前払いのクレジットを先に使い、サブスクリプションを次に使う順とする。
  継続・再開する会話は、ClaudeのオーケストレーターCLIの利用上限時の切替を除き保持した接続を使い、その種別が現在の使用順に含まれない場合に次の継続で使用順の先頭の利用可能な候補へ移す。
  `credits`の残高不足の観測から1時間は、新規の委譲先で`credits`を使用順の後ろへ回し、観測は永続化しない（ユーザー要件。APIクレジットは月1回の付与などで外部から回復するため）。
  Claudeは利用上限で`subscription`から移した委譲先を、使用順で`subscription`が現在の種別より前にあれば、上限の解除予定時刻の後に始まる最初のturnで同じ会話を`subscription`へ戻す（2026年10月18日、ユーザーの発話）。
  Codexは新規の会話だけを使用順の先頭から評価し、移った会話は移行先を維持する（2026年10月9日、ユーザーの発話。既存API会話を維持する理由はキャッシュ効率）。
  切替の事実とprovider名を委譲元の応答・通知・公開状態や継続指示へ加えない（同日、ユーザーの要望。委譲先の混乱を避けるため）。
  エンドユーザー向けの説明と条件ごとの設定例は`docs/guide/claude-code-connections.md`「接続の使い分け」にあり、`atk config --help`からその節のURLを案内する（2026年10月29日、ユーザーの発話）。
- Claude週次枠のペース保護は、端末ごとの設定`claude_worker_quota_guard`（初期値`true`）が有効な環境で働く。
  新規のClaudeサブスク委譲を、対話セッションを含めて一律に警告付きで抑制する（2026年11月30日、ユーザー回答）。
  端末ごとの入切は、Claudeのリセット権を使う週にペース保護を切にして上限まで使うための設定である（2026年12月2日、ユーザー発話）。
  抑制するのは、Claudeの週次全体枠の残り時間ペースでの見込み使用率が閾値（100から余裕幅を引いた値）を超えた時、または到達済み（`reached`）の時である（余裕幅の既定は10%で、リセット直前の100%付近で止まらないようにするため。2026年12月2日、ユーザー発話）。
  余裕幅は端末ごとの設定`claude_worker_quota_margin_percent`（0以上100未満）で変えられる（2026年12月6日、ユーザー発話）。
  余裕幅（Codexの取り置きの幅も同じ）は週の経過に合わせて直線で減らし、週の90%経過で0にする（2026年12月7日、ユーザー発話「リセットまでにちゃんと使い切りたい」。リセットまで遠いうちに速く使っても余裕を残す目的は保つ）。
  5時間枠では抑制しない（同日、ユーザー発話）。
  2026年12月3日に加えた5時間枠の保護は、ユーザーの要件ではなく起票時の対策だったため撤去した。
  上限に達した後は`claude_usage_limit_wait`で解除まで待つ。
  リセット予定時刻を過ぎた観測では止めず、古い観測は取り直してから判定する。
  エージェントが急ぎのバグ修正などで続行すべきと判断できる余地を残すため、`start`の`claude_quota_override`（理由文字列）で1回だけ回避できる。
- Codexの週次枠の取り置きも、Claudeと同じ形の端末ごとの設定で入切と閾値を変えられる（2026年12月7日、ユーザーの要望。以前はプランごとの取り置きが常に有効だった）。
  入切は`codex_worker_quota_guard`（初期値`true`）、閾値は`codex_worker_quota_margin_percent`（初期値は空欄でプランごとの値、数値で上書き）で変える。
  初期値のままなら従来と同じプランごとの取り置きで止まる。
- 対話Claude CodeのCode Modeは共有設定`claude_code_mode`（既定`true`）で制御し、仕事環境など従量課金APIを使う環境では`false`にして無効化できる。
  `payg`接続での`process-loop`起動時は自動で無効にする（2026年11月30日、ユーザー要望）。
- 接続先・資格情報・従量課金の週次予算・Claude週次ペース保護の入切は、private-notesで共有せずホストごとの設定に置く。
  対象は`claude_credits_env`・`claude_payg_env`・`weekly_research_x_env`・`codex_payg_provider`である。
  従量課金予算2キー（`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`）と`claude_worker_quota_*`・`codex_worker_quota_*`の各2キーも同じくホストごとの設定とする。
  別のアカウントのサブスクリプションで動かすホストへ同じAPIキーや接続先・保護設定が適用されることを避けるためである（2026年12月1日・12月2日、ユーザーの発話）。
- 複数ホストで同じ従量課金アカウントを使う場合は、ホストごとの設定`claude_payg_account`・`codex_payg_account`に同じ名前を付け、1つの枠として判定する（2026年12月6日、ユーザーの要望）。
  アカウントの同一性はAPIキーから推測せず、ユーザーが付けた名前で判定する（既定の空文字列はそのホストだけの枠）。
  使用額はそれらのホストの合計とし、上限は各ホストの週次上限の最小値とする。
  上限の設定値がホストで異なる場合は、どのホストも最小値で判定し、画面とCLIに設定不一致と各ホストの値を示す。
  ホストごとの上限で判定すると、同じ合計でもホストによって許可と禁止が分かれ、画面の使用率も閲覧元で変わるためである。
  他ホストの値は、利用枠の画面と同じくSSHで`remote_hosts`の`atk config snapshot --read-only`を実行して読み、各ホストの自ホスト分の使用額だけを合算する。
  取得に成功した値は取得時刻とともに状態ディレクトリの`payg-peers.json`へ保存する。
  並行する照会の保存の順が取得の順と逆になっても古い値で戻さないよう、保存済みの記録より新しい観測だけを書く（別のアカウント名へ移った観測も時刻付きで記録する）。
  画面へ示す保存済みの値も、現在の`remote_hosts`に登録したホストの分に限る。
  取得できない間は最後に取得できた今週の値で合算し、画面とCLIに確認不能と最終取得時刻を示す。
  接続できないだけで共有枠の禁止が許可へ変わらないようにするためである。
  今週一度も取得できていないホストは合算から除いてその旨を示し、そのホストの停止だけで全ホストを止めない。
  合算するのは`remote_hosts`に同じ名前のホストを登録したホストだけであり、登録していないホストは自ホストの使用額だけで判定する。
  atk serveの利用枠の画面は、表示しているホストから参照できるアカウントだけを示す。
- 利用枠に結び付く7つの設定は、アカウントごとの値を共有設定`account_settings`の表に置ける（2026年12月6日、ユーザーが対象を選んだ。Codexの取り置きの2つは2026年12月7日にClaudeの保護と同じ扱いで加えた）。
  対象のうちClaudeのアカウントは`claude_worker_quota_guard`・`claude_worker_quota_margin_percent`・`claude_usage_limit_wait`である。
  Codexのアカウントは`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・`codex_usage_limit_wait`・`codex_fast_mode`である。
  表のキーは`claude:<account_key>`と`codex:<codex_account>`で、どちらも端末をまたいで一致する識別子である。
  観測できない・代替の識別子（`unknown`始まり、`local`始まり）は行のキーにしない。
  解決順は、環境変数、一時指定、アカウントの行、端末の保存値、共有設定の値、既定値である。
  アカウントが分からない時は表を引かず、従来どおり解決する。
  端末の保存値は移行せず、行の無いアカウントに効く値として残す。
  資格情報を持つ`claude_credits_env`・`claude_payg_env`、使用額をアカウント別に集計していない従量課金の週次予算、`config.toml`に結び付く`codex_payg_provider`などは対象にしない。

## 工程別モデル設定とエンジン順の考え方

- 各エンジンの利用枠の性質と適性に合わせて次のように使い分ける（2026年12月2日、ユーザー発話）。
  - Claudeは週次のリセット日時が固定でリセット権も次のリセット日時を変えないため、ペースを守って使い、リセット権を使う週だけペース保護（`claude_worker_quota_guard`）を切にして上限まで使う。
  - Codexは不定期のリセットがあるので優先して使い、ユーザーのチャット用の取り置きだけ残す。
  - agyは5時間枠で週次枠を持たないため残さず使う。
  - Codexは実装では作り込みすぎ、レビューでは細かい指摘に偏る傾向があるため、実装とレビューの両方を同時に担わせることを避ける。
- `codex-balanced`はオーケストレーターの判断（`orchestrate`）と実装（`execute`）でClaudeを先頭に置き、`execute`はagy、Codexの順で続ける。
  `review`・`review_fast`はCodex、Claude、agyの順、`chores`・`chores_fast`はCodex、agy、Claudeの順とする。
  最近のCodexは手を抜く癖と作り込みすぎる癖があり、オーケストレーターの判断と実装を任せられない一方、レビューと雑務は1回で終わり目的がはっきりしているためCodexに向く（2026年12月6日、ユーザー指示）。
  この配置を持つ`codex-balanced`を初期値と同じにする。
  2026年12月2日の初版は、agyの5時間枠を上限まで使う方向で`execute`・`chores`・`chores_fast`の先頭にagyを置き、`review`・`review_fast`の先頭をClaudeとしていた。
- `execute_model`は3エンジンとも`medium`、軽い工程（`review_fast`・`chores_fast`）のagy候補は`gemini-4-hydrogen`を使う（同日、ユーザー発話）。
- Codexの利用枠を優先して消費するため、2026年11月30日にCodex候補の推論量を一段上げた（`execute`を`codex:sol/high`、`chores`を`codex:sol/medium`、`chores_fast`を`codex:luna/medium`）。
  変更時はCodexの週次枠が0%で担当を起動できず、ユーザーの判断で先に統合し、起動の確認は枠のリセット（2026年12月5日21:42 JST）の後に行った。
  - `chores`: 2026年12月6日、役割文書を持つ`similar-review`を`codex:sol/medium`（`gpt-6.2-sol`、`medium`）で起動し、作業ツリーで`execute_model`の古い既定値を述べた記述を探させた。
    最初の応答で返却形式どおりに完了した（該当0行、非該当15行）。
    起動したホストの保存済みの`chores_model`は上げる前の`codex:sol/low`だったため、このWIの指定を根拠に工程の候補を上書きして起動した。
  - `chores_fast`: 同日、`codex:luna/medium`（`gpt-6-luna`、`medium`）で`explore`の担当を起動し、`chores_model`・`chores_fast_model`の初期値と、その値を確かめるテストを調べさせた。
    最初の応答で返却形式どおりに完了した。
    `chores_fast`を工程に持つ現行の役割文書は無く（`launch_prompts.py`の`pick-wi-explain`は旧形式の読取互換だけ）、この工程を使うのは`explore`・`shell`の軽量起動のため、`explore`で確かめた。
  - `execute`: 起動の確認は行っていない。
    2026年12月2日にユーザーが「executeのhighはいまいちだったので全部mediumにしちゃって」と指示し（033a0d63e）、初期値は`codex:sol/medium`（上げる前と同じ値）へ戻った。
    上げた候補はこの後発の判断で退けられたため、`execute`の起動確認は失効したものとして扱う。
  - `orchestrate`と`cli`は確認の対象外とした。
    `repository-process`は2026年11月30日に撤去され（[design-process-loop-ownership.md](design-process-loop-ownership.md)）、`orchestrate_model`は`atk run-skill`、`cli_model`はprocess-loopのオーケストレーターという最上位のセッションだけが使い、`agents_server`から起動する役割文書を持つ担当が無いためである（`cli_model`は後に撤去した）。
- `orchestrate_model`はagyを候補へ補わず、ClaudeとCodexの2エンジン順のまま扱う（2026年12月2日、ユーザー発話）。
- process-loopのオーケストレーターCLI用の設定`cli_model`はオーケストレーターCLIの撤去で使う場所が無くなったため2026年12月6日のユーザー指示で撤去した。
  設定ファイルに残った値は知らない設定キーとして無視する。
- 他の4つのエンジン順（`codex-primary`・`codex-near-primary`・`claude-balanced`・`claude-primary`）は従来の先頭エンジンとClaude・Codexの相対順を保つ。
  これら4種では`execute`・`review`・`review_fast`・`chores`・`chores_fast`の3番目に`agy`を置く。
- エンジン順（`atk config engine-order`）の適用は各`*_model`に定義されたモデル名とeffortを保ったまま、登録済みの候補の並び順だけを入れ替える。
  現在値に無いエンジンの候補は追加しない（2026年12月2日、ユーザーの発話）。
- 利用上限後の再開は、起動形態ごとに扱う。
  解除待ちのagents_serverの委譲先と背景waitは保持する。
  2026年11月23日時点では初期の候補を委譲でCodex先頭、オーケストレーターでClaude Code先頭としていたが、2026年12月2日に3エンジン構成（`codex-balanced`）へ改め、2026年12月6日に上記の配置へ改めた。
  初期の待機設定ではCodexの5時間枠の解除を待ち、週次枠などは使えるreset許可で消費しなければ次の候補へ進む。
  利用枠の観測値は候補順に影響させない。
- 端末で`codex`を直接起動した対話画面は、利用上限の解除後に自動再開しない。
  外部からの`codex queue`は画面を閉じた会話も無人で再開させ、送信側が画面の終了を判別できないためである（2026年10月24日の実機観測、[design-agents-runtime-handoff-resume.md](design-agents-runtime-handoff-resume.md)）。
  解除後は発話で続ける。
- 使用順は先頭から評価し、認証が未設定の種別は除く。
  使える接続が1〜2種しかない環境でも同じ使用順のまま設定済みの接続だけを使うためである。
- Codexの`subscription`はprovider `openai`をChatGPTログインで使う場合だけを指し、APIキーのアカウントでは候補から除いて`codex_payg_provider`への`openai`の設定を案内する。
  従量課金が明記した役割だけで使われることを、アカウント種別によらず保つためである。
- APIクレジットはClaude APIとAgent SDKを対象とし、Claude Codeを対象外とするため、`claude` CLIで起動するClaudeのオーケストレーター（process-loop）は`credits`を除く。
- 上限の解除予定時刻は所有MCPサーバーのメモリーだけに置き、解放後の再開は保持した接続を使う。

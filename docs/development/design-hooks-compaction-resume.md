# 会話圧縮と利用上限後の再開予約の設計記録

[設計記録の索引](design.md)

## メインの会話圧縮予約

Claude Codeのメイン会話の圧縮（手動の`/compact`、自動、`compact_conversation`の予約）は、要約モデルを呼ばずに復元通知へ置き換わる。
要約の料金と待ちはなく、復元で原本や作業契約を読み直す分の費用だけが残る。
原本の記録を解決できない時（解決のスクリプトの失敗・例外・標準出力の切り詰め）と、組織設定で`session.compact`の置換が省かれるときは、標準の要約になる。
Agentツールの子は標準の要約になる。
先行要約（`precompute`）は、メインでは原本の記録を解決できたときに見送り、子では常に見送る。
子は後任へ渡す設計なので、先行要約は使う前に渡されて無駄になりやすいと推論した（子の`precompute`は実機で観測していない。2.1.336の子の圧縮36件はすべて先行要約を使っていた）。
代償として、子が後任への渡しに失敗して自動圧縮まで進むと、同期の要約を待つ（窓100kで1回約12〜18秒）。
Codexの圧縮はこの仕組みの対象外で、ホストがLLMで要約を作る。
実機の観測と再検証は[監査記録](audit-records-compaction.md)「agent-toolkit/hooks/compact_conversation.ts：要約モデルを呼ばない圧縮：2026年12月8日」にある。

`compact_conversation`はClaude Codeのメインへ引数なしの会話圧縮予約を提供する。
既存agents_server MCPが予約を受け付け、設定PreToolUseとMCPの双方でメイン限定を確認する。
会話内modの確認応答を受けて受付を返し、同じmodがターン間で圧縮を実行する。
Codexにはこのmodを配らない。
turn実行中の予約はturn完了へ持ち越す。
自動圧縮の発動条件はホストの設定に従い、バックグラウンド待機からは予約しない。
状態保存と通知後の復元は`agent-toolkit:delegate/SKILL.md`が所有する。
2026年10月9日のcommand.run方式の観測と同月23日のturn間の契約は監査記録へ保持し、現在の実行方法の観測は2026年12月8日の項にある。
終了要求へ混ぜる案は、再予約できる圧縮とセッションを終える操作の寿命が異なるため採らない。
対話UIと非対話の結果、ホストのバージョンと再検証手段はaudit-records.mdの会話圧縮予約の項に保持する。

公開`session.compact`の主会話を処理するときは、会話IDから一意に解決した原本ログの所在を返し、要約モデルの呼び出しを省く。
原本の解決を別の同期管理表へ保存せず、既存のsession記録解決を使う。
未解決・例外では標準の処理を保ち、agentId付きでは`precompute`だけを見送って他は標準の処理を保つ。
同じpluginが呼ぶ`$.session.compact()`は、ホストが再入として扱って置換hookを実行しないため、標準の要約になる。
観測は監査記録の2026年11月2日（2.1.316）と12月8日（2.1.339）の項にある。
そのため予約はホストの`compact`コマンド（`command.run`）で実行し、原本置換hookを通す。
自動再開つきの予約は、対話画面がなければ圧縮ごと取り消して通知する。
`command.run`が例外なく戻れば圧縮済みとして扱い、自動再開へ進む。
組織ガードで置換hookが省かれる環境でも、ホストの標準の圧縮は実行されるためである。
原本を使う復元は要約を生成するホストでも共通とし、目的・最新訂正・認可・未完了を発話順・主体・参照位置から確認する。
組織ガードで`session.compact`が省略される場合も登録は残し、設定PreCompactから原本復元を優先する短い要約を依頼する。
PreCompactは要約APIそのものを省略する契約ではない。
実機の適用範囲と再検証はaudit-records.md「agent-toolkit/hooks/compact_conversation.ts：原本参照圧縮：2026年11月2日」にある。

## 再起動と同一会話への反映

ユーザーが入力した`/restart`では、設定hookが実測したバックグラウンド待機の共有一覧から、既存の所有照会が子担当を返す`atk agents wait`だけを停止する。
一般のバックグラウンド処理は停止しない。
停止後は会話別の再開印を保存し、次のSessionStartが送信前に消費して自動続行を1回だけ予約する。
modからの`/restart`制限を回避する経路は作らない。

`apply_runtime_changes` はメインから対象を予約する。
受付を回収した予約は、メインの次のモデル呼び出しの境界でそのターンを区切って反映する。
巡回のオーケストレーターのようにREPLやStop hookの追加文脈でターンを終えない会話では、ターンの完了を待つと反映されないためである。
受付期限を過ぎた予約も、同じターンが続く限り区切って反映する。
ユーザーがターンを中断したときは取り消す。
ホストがアイドルになった後、公開のMCP再接続コマンドを先に実行し、プラグインを再読み込みする。
受付から最大1分間は、反映を予約した会話のStopで巡回の終了操作だけを求めない。
MCPを呼べないときは、対話会話に登録したmodの `mcp__agent-toolkit__reconnect_mcp` から `agents_server` の再接続を予約する。
再読み込み前に消費状態と個別応答を会話状態へ保存し、操作の重複実行を防ぐ。
途中でmodが再読み込みされた場合は、応答済みと未確認を区別して継続を通知する。
受付、コマンド応答、反映後の動作確認はそれぞれ独立した結果として扱う。

## 利用上限後のメインの再開予約

メインの利用上限では、StopFailureのコマンドhookが再開要求を保存し、Function hooksの`turn.complete`が既存の再開予約へ接続する。
Remote Control接続ではホストの自動継続が自動で始まらないため、起動形態に対応した再開の契機を確保する。
`turn.complete`の時点で`five_hour`か`seven_day`の使用率が100%以上の場合も、要求の保存がなくても同じ予約へ進む。
`usage_limit_resume.ts`は要求を`consumed`へ変え、解除予定後に同じ会話へ継続指示を送る予約をsessionごとに1件保持する。
解除予定後に別turnが始まっていれば重複投入せず、予約の表示は投入・取消時に除く。
`isDelegated`が真のsessionと`agentId`を持つturnは対象から外す。
コマンドhookが要求の保存、modが再開予約、usage-limit手順が再開後の工程を所有する。
agents_serverは委譲先の解除待ちを所有する。
解除待ちの委譲先と背景waitは保持する。
猶予通知の実行中サブエージェントの説明は同じ会話のAgentを指し、独立したagents_serverの解除待ちへ当てはめない。
猶予時にモデルがcronを予約する案は、最初から拒否されたturnでは操作機会がなく、規範の想起も必要となるため採らない。
Remote Controlを無効にする案はユーザーの遠隔操作を失わせるため採らない。
組織設定で省略される`classic.*`への依存を外し、コマンドhookの要求を`turn.complete`へ渡す。
予約のタイマーはsession内にあり、module再読み込みで失われる。
ホスト挙動の典拠は[mods API](https://code.claude.com/docs/en/plugins/mods/api)と[reference](https://code.claude.com/docs/en/plugins/mods/reference)で、2026年10月14日にClaude Code 2.1.299で確かめた。
再検証ではStopFailureの`rate_limit`からメインだけが再開要求を作ることを`agent-toolkit/agent_toolkit/_hooks/stopfailure_notifier_test.py`で確かめる。
要求の消費と予約は`agent-toolkit/hooks/usage_limit_resume.test.ts`で偽の使用率・時計・turnを与え、猶予後のturn完了、予定時刻不明、既再開、委譲先除外と表示回収を分けて確かめる。
実上限時の`percentUsed`と、猶予後にターンが打ち切られたときのStopFailureの発火は観測しておらず、予約の永続化は検証の範囲に含めない。
Remote Control接続での猶予通知と解除後のturnの対応付けは[audit-records-usage-limit.md](audit-records-usage-limit.md)「agent-toolkit/skills/report-to-user/SKILL.md：利用上限の猶予通知を受けたときの続行と再開：2026年10月14日」にある。

## 会話の容量の区切り（委譲先とオーケストレーター）

区切りは3段で広げた。
第1段は対話メイン、第2段はagents_serverの委譲先とオーケストレーター、第3段はホストの組み込みの子（Claude Codeの`Agent`とCodexの`spawn_agent`で起動した子）を対象とする。
境界は`agent_toolkit._common.context_policy`の`BOUNDARY_TOKENS`（385k）で、オーケストレーターだけは`ORCHESTRATOR_BOUNDARY_TOKENS`（280k）を使う。
Codexは別の値を使う（下の「Codexの単価が上がる手前の区切り」）。
値の理由は[design-process-loop-llm-orchestrator.md](design-process-loop-llm-orchestrator.md#交代)にある。

WI `20261203-111301-001.md`の第2段で、区切りの通知と同じ使用量の読み方（`context_usage_record.py`）を委譲先とオーケストレーターへ広げた。
委譲先は自分で圧縮を予約できない（予約はメイン専用の`compact_conversation`）ので、処置は停止と交代である。
ホストの自動圧縮は委譲先でも起きる（2026年12月9日の集計で、agents_serverが起動したClaudeの委譲先の記録ファイル508件のうち16件に19回）が、作業の区切りを選ばない安全網であり、区切りでの処置には使わない。
委譲先はPostToolUseの通知で境界を超えたと知り、残る作業を終えられなければ再開情報を残して`続行できない区分: context_handoff`で返す。
委譲元は返却の区分を見て`handoff_from`で後任へ渡し、完了した返却では交代しない。
前任の終了と中間の子の終了は`handoff_from`の起動側が確かめるので、書き込みの主体は重ならない。
サーバーが結果の受領時に使用量を読み直して交代を決める案は、結果を返す4つの経路が非同期の処理から呼ばれ、記録ファイルの読み取りを持ち込むため採らない。
委譲先は自分の記録を同じ定義で読めるので、判定は委譲先に置き、サーバーは返却の区分から次の操作を案内するだけにした（`result_projection.py`）。
ホストの強制圧縮の直前に一律に止める方式と、使用量だけを見て常に動く別の処理は作らない。

オーケストレーターも委譲先の印を持つが、`context_handoff`で返してもスーパーバイザーは交代させない。
hookはスーパーバイザーがオーケストレーターを起動する作業ディレクトリ（`<状態領域>/process-loop/supervisor/work`）を`cwd`で見分け、オーケストレーターには`atk wi process-loop handoff`で交代を求める通知だけを出す。
起動時の工程名（`orchestrate`）を環境変数で委譲先へ渡す案は、Claude・Codexの起動と再開の全経路へ値を通す必要があり、判別の用途に比べて変更が大きいため採らない。
オーケストレーターが作業ディレクトリの外へ移った後の発火では委譲先向けの通知になるが、スーパーバイザーの伝言が同じ境界で交代を促す。

オーケストレーターの交代の目安は同じ境界を使い、区切りを待たずに交代させる上限`ROTATION_CEILING_TOKENS`はホストの安全網`HOST_FALLBACK_TOKENS`の9割（450k）に置く。
旧値の目安400k・上限600kでは、配布するホストの安全網500kが上限より先に発動し、オーケストレーターの会話の途中で強制圧縮が起きえた。
上限を安全網より下に置けば、turnの区切りで判定するスーパーバイザーが先に交代させる。
turnの途中で上限を越えて安全網まで伸びたときは、ホストの強制圧縮が安全網として残る。
目安と上限の初期値は、公開後にオーケストレーターの交代の頻度と処置点の観測で決め直す。

会話類型ごとの使用量の取得元と処置は次のとおりである（2026年12月7日、Claude Code 2.1.337、codex-cli 0.174.0の手元のコードと記録で確かめた）。

| 会話類型 | 使用量の取得元 | 判定の時機と処置 | ホストの安全網 |
| --- | --- | --- | --- |
| Claude Code・Codexの対話メイン | その会話の記録（第1段） | PostToolUseの通知。明示圧縮 | Claude Codeは配布設定の500k（2.1.337の手元の記録では約467kで自動圧縮）、Codexは配布設定の265k |
| agents_serverのClaude委譲先 | その会話の記録。SDKのhookは`agent_id`を持たずメインの文脈として通知が届く | 同上の時機。`context_handoff`で返して交代 | `setting_sources`に`user`があり、配布した`autoCompactWindow`を読む（2026年12月9日の集計で発動を確認） |
| agents_serverのCodex委譲先 | そのthreadのロールアウト記録。`codex_instructions.py`が`hooks.codex.json`と`features.hooks`を渡す | 同上。境界は230k（「Codexの単価が上がる手前の区切り」） | `config.toml`の`model_auto_compact_token_limit`（265k。App Serverでの発動は12月13日に500kで観測） |
| process-loopのオーケストレーター | agents_serverの`context_tokens`（ClaudeはSDKの`get_context_usage`、Codexはそのturnの`thread/tokenUsage/updated`） | スーパーバイザーがturnの区切りで、境界超過で1回知らせ、上限で交代 | 委譲先と同じ |
| Antigravity・OpenCodeの委譲先 | agents_serverの`context_tokens`だけ（hookは通知しない） | 未対応 | Antigravityは`AGY_CLI_AUTO_COMPACT_OVERRIDE`。OpenCodeは未確認 |
| Claude Codeの`Agent`の子 | 親の記録の横の`<会話ID>/subagents/agent-<agent_id>.jsonl`で、`isSidechain`かつ同じ`agentId`の行の`usage`（hookの`transcript_path`は親の記録を指す） | 子の中のPostToolUseの通知だけ。`context_handoff`で返し、親が後任を起動 | 親の自動圧縮の窓を継ぐ。ユーザーやプロジェクトのエージェント定義（`.claude/agents/`）の`autoCompactWindow`は窓を下げるだけで、プラグインのエージェントの定義では無視される |
| Codexの組み込みの子（`spawn_agent`） | hookの`transcript_path`が指す子自身のロールアウト記録。`token_usage_record`は`thread_id`が子の行だけを使う。`token_count`はthreadの欄を持たず、子自身の記録にある行をそのまま使う。`token_usage_record`の行の`session_id`とhookの`session_id`は、どちらも親の会話IDである | 同上。`turn_id`は子のturn。境界は230k | 親の`model_auto_compact_token_limit`（配布設定の265k）を継ぐ。機能`subagent_default_context_limits`を有効にしたときだけモデルの既定へ戻る（既定は無効） |

手動照会は会話IDから記録を検索した。
PostToolUseは同じ境界で判定する。
子のIDがない場合、記録パスと、Codexではturn IDがあるときに限り使用量を調べる。
失敗hookでは観測せず、必要な入力がない場合も通知しない。
通知がなくても境界未到達とは限らない。
手動照会の撤去はホストの自動圧縮を変更しない。
未対応の行は合格扱いにしない。

### Codexの単価が上がる手前の区切り

OpenAIの単価は、1応答の入力が272k（`context_policy.CODEX_LONG_CONTEXT_TOKENS`。`model_pricing`の`long_after`と試験でそろえる）を超えると入力が2倍、出力が1.5倍になる。
2026年12月13日11時〜18日17時のeuryaleでは、Codex（gpt-6.3-astra）の費用4,109ドルのうち、入力が272kを超えた6,950応答（全体の18%）が2,063ドルを占めた。
費用の83%はキャッシュ読み取りで、会話の大きさがそのまま費用になっていた。
費用の大きい委譲先は385kの区切りの通知を受けた後も「この会話で終えられる」と判断して続け、ホストの自動圧縮（500k）まで約200応答を重ねていた。

そこで、Codexの区切りを次のとおり下げる。

- Codexの会話は、対話のメインも委譲先・組み込みの子・オーケストレーターも、区切りの通知を`CODEX_BOUNDARY_TOKENS`（230k）で出す。
  文面に単価が2倍になる理由を書き、委譲先と子には返却を書くだけで終わる場合を除き引き継がせる。
  オーケストレーターの区切りを待たずに交代させる上限は`CODEX_ROTATION_CEILING_TOKENS`（255k）にする。
- Codexの配布設定の`model_auto_compact_token_limit`を`CODEX_FALLBACK_TOKENS`（265k）にする（`scripts/sync_generated_files.py`が生成する）。
  区切りでの処置が機能しなかったときの安全網で、単価が上がる前に圧縮する。
  対話も同じ値にすることは、2026年12月18日にユーザーが選んだ（[Codexのコンテキスト長設定](concepts-codex-context.md#codexのコンテキスト長設定)）。
- 同じ期間の記録（486会話）では、起動直後の会話は中央値約22k、自動圧縮の直後は約66k、1応答の増分は平均約1.1kだった。
  265kで圧縮しても5日で49回、圧縮の間は中央値約260応答で、圧縮が作業を頻繁に止めることはない見込みである。
- 同じ期間の記録で、区切りLで会話を100kへ縮めたとして見積もると、Lが230kのとき4,109ドルが約2,556ドルになる。
  Proの枠でも272k超を2倍に数えるかは確かめられていない（OpenAIの資料はEnterprise・Eduに割増がないことだけを明記）。
  2倍に数えない場合でも、3,088ドルが約2,556ドルになる見込みである。
- Claude Haiku 5.5も100k超で単価が上がるが、同じ期間の費用は0.52ドルで、対象にしない。
- 効果は、反映後の同じ集計で、Codexの応答のうち入力が272kを超えた応答の費用の割合で確かめる。

### 組み込みの子（第3段）

WI `20261207-011045-001.md`で、第1段・第2段と同じ境界と使用量の読み方を組み込みの子へ広げた。
子も自分で圧縮を予約できない（ホストの自動圧縮は子でも起きる。[audit-records-compaction.md](audit-records-compaction.md)の「子の自動圧縮4回」）ので、委譲先と同じく再開情報を返却に書き、未完の単位を`context_handoff`で返す。
親は委譲元として、`agent-toolkit:delegate/references/delegation-receiving.md`のとおり後任を起動する。
完了した子は交代しない。
hookは`agent_id`を持つ発火を子として扱い、委譲先やオーケストレーターの判定より先に子の通知を出す。
通知済みの印は子ごとに分けて親の会話の状態に置くので、親や別の子の印と混ざらない。

使用量の取得元は2026年12月7日に手元の記録とホスト本体で確かめた。
Claude Codeの子の記録296件では、自動圧縮36件がClaude Code 2.1.336で約360k〜375kで起きていた。
配布設定の`autoCompactWindow`が400kだった時期にあたり、子が親の窓を継ぐことと合う。
2.1.337の本体では、子の窓は親の窓と、ユーザーやプロジェクトのエージェント定義の`autoCompactWindow`の小さい方になる。
プラグインのエージェントの定義の`autoCompactWindow`は無視され、親の窓がそのまま使われる。
配布設定を500kへ上げた後は、境界（385k）から窓の名目値（500k）まで115kある。
実際の自動圧縮はメインの記録で約467kで起きており、境界からその発動点までは約82kである。
Codexの子では、PostToolUseのhookが`session_id`に親の会話ID、`agent_id`に子のthread IDを持って発火していた。
2026年12月5日のcodex-cli 0.173.0の子について、agent-toolkitのhook状態に子のthread IDの通知記録が残っていたことで確かめた。
hookの入力の組み立てはcodex-cli 0.174.0のソース（タグ`rust-v0.174.0`の`codex-rs/core/src/hook_runtime.rs`の`run_post_tool_use_hooks`）で確かめた。
`session_id`はagentの系列の識別子（親の会話ID）、`turn_id`は子のturn、`transcript_path`は子自身のロールアウト記録、`agent_id`は子のthread IDである。
`transcript_path`がないときは`agent_id`からロールアウト記録を探す。
子の設定は親の設定の複製で（`codex-rs/core/src/agent/child_config.rs`の`build_agent_shared_config`）、自動圧縮の上限も親の値を継ぐ。
機能`subagent_default_context_limits`（開発中、既定は無効）を有効にしたときだけ、上限を外してモデルの既定（窓の9割）に戻す。
通常の自動圧縮は子にも働き、子を対象から外す設定はない。
開発中の機能`async_compaction_root_only`は、ターンと並行して先に要約を作る圧縮（機能`async_compaction`、既定は無効）だけを親に限るもので、通常の自動圧縮は変えない。
子で境界を超えた事例と、子の自動圧縮の実機の発動はまだ観測していない。

第2段の公開時点では、PostToolUseの呼び出し口がメインに限る判定（`is_main_agent_context`）の内側にあった。
そのため、agents_serverの委譲先とオーケストレーターには通知が届いていなかった。
第3段で呼び出しをその判定の外へ出し、主体の判別を通知の側に置いた。
第2段の効果（委譲先での`context_handoff`の返却と`handoff_from`での後任の起動）は、この修正の公開後に観測する。

## Codexのコンテキスト長設定

[Codexのコンテキスト長設定](concepts-codex-context.md#codexのコンテキスト長設定)の目的（頻繁な自動圧縮による待ち時間と進行の阻害を避ける）から、エージェントが次のとおり決めた。

- Codexの配布設定は`model_context_window=1000000`を保つ。
  これを減らす、またはモデルの標準へ戻す変更は、別の改善で圧縮の頻度と待ち時間が許容範囲に下がることを、実作業の記録で観測してから行う。
  設定の生成結果とテストの一致は、この目的の達成を表さない。
  2026年10月23日に、条件付きの問いを条件の観測なしに採って削除し、11月1日のユーザーの指摘で戻した。
- 区切りでの処置は平均の処置点を400k前後とする。
  Codexの会話は、単価の境界の手前に下げる（「Codexの単価が上がる手前の区切り」）。
  2026年12月4日のユーザーの是正で、ホストが作業の途中に強制圧縮する方針を改めた後の判断である。
  400kは、2026年11月23日のユーザーの指示で強制圧縮の境界をそろえた値を引き継ぐ。
  初期境界は、以前の境界350kに対し実際の処置が約365kだった1件を手掛かりに、400kから上振れの15kを引いて選んだ。
  平均への到達は公開後に観測して判断する。
- ホストの強制圧縮は、区切りでの処置が機能しないときの安全網として残す。
  Claude Code、Codex、Antigravityの配布設定は、`agent_toolkit._common.context_policy`にある同じ安全網の値から生成する。
  Antigravityには現段階で区切りでの処置を追加しない。
- 設定値はCodexへの宣言であり、モデルが実際に受理できる上限とは別である。
  100万トークンの実受理やモデル能力の変更は保証しない。

### Responses APIの永続モードと会話圧縮

[Responses APIの永続推論](https://developers.openai.com/api/docs/guides/persistent-reasoning#manage-a-deadline-across-requests)では、会話圧縮から再開しても推論の期限は延びない。
[会話圧縮の仕様](https://developers.openai.com/api/docs/guides/compaction)は、既存の状態や推論の要点を小さくして引き継ぐ仕組みを示す。
これらはCodex CLIの圧縮後の品質や、圧縮を省けることを保証しない。

作業の区切りで処置し、ホストの強制圧縮を安全網に残す方針は維持する。
この方針を見直すには、同じ作業・モデル・Codexの版で、圧縮前後に作業要件と引き継ぎ情報を保てたか、作業の中断に何秒かかったかを比較できる記録が必要になる。

## ユーザーの要求と見直しの基準

メインの会話圧縮の予約はユーザーの要求であり、作業契約の復元配送と状態の統合は別の具体化を含む。
圧縮の予約が働かない場合は、ホストの標準の圧縮と、作業記録・原本からの復元を使う。
利用上限の解除後の再開の自動化はユーザーの要求で、mod予約とタイマーの選択はエージェントの具体化である。
旧再開方式には解除から約8分の遅れなどの報告があり、解除を待つ正当な時間とは区別する。
予約が働かない場合は、正規の解除を待って同じ会話を明示的に継続する。
予約を整理する場合は、同じ解除条件での所要と再開の成功で比べる。

## 圧縮後の要約が同期処理で打ち切られた事例

圧縮後の要約は、WI `20261123-012545-001.md` に記録された事例では内部の15秒上限に達し、手動では約45秒で成功した。

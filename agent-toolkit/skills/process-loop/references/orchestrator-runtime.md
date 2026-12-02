# 統括セッションの起動・終了・再開と制御

統括の操作を提案・実行する担当が起動形ごとの違いを踏まえ、稼働中の巡回の進捗や会話を失わずにユーザーの指示を適用できるようにする。
この資料は、統括の起動形ごとの起動・turn終了・再開の違い、起動コマンドが届ける次にやることの扱い、中断と終了、稼働中の外部制御の範囲を示す。
統括の操作を提案・回答する前に、起動形、turn終了、プロセスの終了、会話を再開する契機を分けて判断する。
稼働中の入力・モデル・effortの変更は「外部制御とモデル・effort」で適用条件を選ぶ。
下表のコマンドは実装から確認した比較用の抜粋であり、実行時は公開コマンドの`--help`を使う。
実装の所在と設計の経緯は、開発リポジトリの`docs/development/design-process-loop-control.md`、`design-cli-run-skill.md`、`design-agents-runtime-state.md`にある。
配布環境でこれらが無い場合は、plugin rootの`agent_toolkit/_atk/wi/process_loop*.py`、`agent_toolkit/_atk/run_skill.py`、`agent_toolkit/_agents_server/`と公開ヘルプから確かめる。

## 起動形の比較

| 起動形・engine | 起動と最初の入力 | turn終了とプロセスの扱い | 再開・外部制御 |
| --- | --- | --- | --- |
| process-loop・claude | 対話型の`claude --model … --effort … <入力>`を常駐の端末のフォアグラウンドで起動する。初回は目的文、再開は元の目的の続行入力 | ターン終了は会話の終了ではない。ランチャーは対話CLIの終了を待つ | IDによる再開と利用上限後の再開は、起動元が同じ会話を圧縮してから`--resume`する。会話選択画面は使わない |
| process-loop・codex | 対話型の`codex --model … -c model_reasoning_effort=… <目的文>`を常駐の端末のフォアグラウンドで起動する | ターン終了後も対話CLIは操作を待つ | 上限を検出するとCLIを止め、常駐時だけ次の起動で候補の可用性を確かめる。同じ会話の再開は予約から`codex resume`へ接続 |
| process-loop・agy | 対話型の`agy --model … --effort … --mode auto -i <目的文>`を常駐の端末のフォアグラウンドで起動する | ランチャーは対話CLIの終了を待つ | 再開指定は`--conversation`。IDを省略した会話選択は非対応 |
| run-skill・claude | 非対話の`claude -p --model … --effort …`。初回入力は目的文 | 報告用UWIの保存を確かめられない場合はStop hookが警告する。バックグラウンドタスクの完了待ちのturn終了は許し、完了通知で再開する。最終応答でCLIが終わり、起動元が報告の保存を検収する | 利用上限の解除後は`claude -p --resume`で自動再開。明示再開は`atk run-skill --resume <RUN_ID>` |
| run-skill・codex | 非対話の`codex exec --model … -c model_reasoning_effort=… --json <目的文>` | 同上 | 利用上限の解除後は`codex exec resume`で自動再開。明示再開はRUN_ID |
| run-skill・agy | 非対話の`agy -p <目的文> --model … --effort … --output-format stream-json` | 同上（変換層経由） | 明示再開は`--conversation`。利用上限の自動再開はCLI出力から上限を検出できた場合だけ |
| agents_server通常委譲 | claudeはClaude Agent SDK、codexはApp Serverの`turn/start`、agyは`agy acp`へ、prompt・`model`・`effort`を渡す | turnの結果を管理して公開する。対話端末の入力待ちとは別の管理 | `send_message`は実行中turnへ配送し、終了済みなら同じ会話を再開する。Antigravityは先行turnを中断して新たなturnを開始し、OpenCodeは実行中の配送を拒否する。`kill`はturnへの中断要求 |
| ユーザーが直接操作する対話中のメイン | ユーザーが起動引数と入力を選ぶ。統括用ランチャーは適用されない | turn終了後は入力を待つ。統括とrun-skill向けのStop hookの続行判定は働かない | ユーザーの入力とホストの再開操作。Claude Codeの`/restart`・`/update`は同じPID・会話IDで再起動し、modが自身のバックグラウンドwaitを停止した場合だけ自動で続行する |

process-loopとrun-skillは、最初の入力で作業を名指しする。
process-loopの統括のターン終了は会話の終了ではなく、待機の完了通知と起動コマンドの通知で同じ会話が続く。
会話の区切りは交代（`rotate`）で行う。
agents_serverの配送結果と、受信側が本文を読んで処置したことは別々に確かめる。
長いツール実行の途中へ即座に割り込めるという案は、該当engineの配送条件を確かめてから出す。

## 対象の分担と単回実行

CLIは対話セッションを起動し、そのセッションが複数リポジトリの仕事を進める。
統括の手順はprocess-loopの本文、対象ごとの配分はprocess-wiのall-reposの手順を使う。
`--once`は対話CLIが終了した後に再起動しない指定である。
Codexの上限を検出した単回実行の終了0はCLIの停止を示す。
処理の完遂は、統括が保存した対象別の結果と残工程で確かめる。
登録全体を手動で1回だけ処理する場合は `process-wi all-repos` を選ぶ。

### Herdrで起動した場合

Herdrのペインで起動しサーバーが稼働していれば、ランチャーは承認か質問で停止している状態を観測する。
`blocked` が10分続いた時に1回通知し、ペインを開いて画面を確かめるよう案内する。
通知を表示するには、Herdr側で通知を有効にしておく。
`idle` や `done` は通知の対象外で、表示や通知で入力・再起動・完了判定を行わない。
`herdr pane get` の表示用メタデータでは、`atk_process` に「巡回」、`atk_lanes` に統括配下の稼働中の会話がある準備済みレーンの数を示す。
レーンを集計できない場合は数値の代わりに「未確認」を示す。
Herdrの外や、Herdrとの接続・状態照会・表示・通知に失敗した場合も巡回は続く。
Herdrの監視だけが止まるため、通知が来ないことを承認や質問がない根拠にしない。

## 常駐・単発・明示再開の違い

- `atk wi process-loop`の統括は次の交代までの区間を同じ会話で続け、随時取り込みと並行して公開する。
  統括CLIの終了後に次の会話を起動する。
  予約なしの終了後の起動は新しい会話であり、残件だけを理由に同じ会話を自動再開しない。
  `--once`、abort・ユーザーの中断では、完了報告に `completion_report: true` を付け、結果とwriterの終了を検収して通常終了する。
  公開単位を1つ検収した時と、rotateの項目を受けた時は、`rotate --handoff-file` で新しい統括へ交代する。
  配下の所有は後任が引き取り、後任は固定の手順1から始める。
- process-loopの手動の `resume [ID]` は次の実起動への予約である。
  予約は起動の成功で1回消費し、起動前の失敗とabortでは保持する。
  再開は未完了の元会話・候補・計画・`lane_session_id`と、保持したモデル・effortを再利用する。
- run-skillの`--resume <RUN_ID>`は保存した入力・報告先・残時間・会話を再利用し、同じ対象のロックと旧実行主体の終了を確かめ、未完了の実行だけを再開する。
  `review-session batch`も同じ非対話起動を使い、対象の確定と分析結果の検収はbatch側が行う。

## 委譲元の回収

- Claude CodeとCodexのメイン、および子を持つClaude Codeの委譲先では、フックが上り通知の送信元と件数を案内する。
  案内が出たら `atk agents wait` で本文を受け取る。
  同じ通知の本文は `notices` に1回だけ返る。
- 終了した前任の子や、中間の子がturnを終えた後も稼働する孫は、MCPの `transfer_ownership` で引き取ってから新しい委譲元で待機する。
  孫には `session_id`、前任の子を引き取るには `predecessor_session_id` を渡す。
  前任の子を個別に選ぶ場合は `session_id` も加える。
- 旧会話で到着だけを案内した通知も後任が回収できる。
  本文まで回収した通知や結果は再配送しない。

## 次にやることの項目

起動コマンド（前景の`atk wi process-loop`。交代をまたいで動き続ける）は、60秒ごとに観測して次にやることを判定する。
届ける経路は起動入力、PostToolUseの通知、`atk agents wait`の`status: process_loop_signal`の行、`atk wi process-loop wait`の本文で、同じ項目を会話ごとに1回だけ届ける。
統括は経過時間を測らず、届いた項目を下表で処置する。
閾値は起動コマンドが持ち、統括は項目の事実とプロジェクト規範の対応だけを行う。

| 項目 | 届く条件 | 処置と読む資料 |
| --- | --- | --- |
| merge | 巡回の対象のinboxに、取り込み前のマージ用AWI（`source: implement`で`merge_branch`を持つ）がある。項目の先頭に置き、30分ごとと区切りごとに届け直す | 他の候補より先に、統合を行うレーン担当へ取り込みを指示する。統合だけで成果が届くため、レーンの空き待ち・レーン数の上限・新しい割当の一時停止の対象にしない。手順は`agent-toolkit:implement/SKILL.md`「マージ用AWIの処理」 |
| rotate | 前の区切りから3時間、統括の会話の稼働が20時間 | 原子的な操作を終えた区切りで、process-wiのall-reposの「統括の交代」で交代する |
| publish | 対象に未公開の統合がある。優先WIの統合か、汎用の期限（10件か、最初の未公開commitから2時間30分）への到達を本文に示す | 本書「継続中の公開と更新」に該当したら、process-wiの公開工程の「独立した公開単位」で公開担当を起動する |
| release_check | 系統がリモートの既定ブランチと異なる対象に未リリースのcommitがある間、30分ごと | 対象プロジェクトのリリース手順で要否を判定させる。process-wiの公開工程の「公開状態の検収と再起動」の手順3で公開担当へ渡す |
| version_mismatch | `atk serve versions`の不一致か、ホスト本体の版が区間の開始時と異なる | 更新・再起動の要否を判定し、取り込みが要れば交代する。後任が`atk serve versions --published <公開OID> --published-branch <developまたはmaster>`で稼働版を検収する。dotfilesの運用対象と確認操作は`docs/development/operations-services.md` |
| new_work | 新着AWI、新たに回答されたUWI（CI失敗とIssue・PRの定期確認で保存されたAWIを含む） | 固定の手順2で`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」により判定する |
| `abort`の通知 | `atk wi process-loop abort` | 本書「中断と終了」 |
| 追加指示の通知 | `atk wi process-loop instruct` | 現在の会話で、対象に関係する部分を適用する |

起動コマンドは、ほかに次を統括の会話の外で行う。

- 30分ごとに、統括と会話を共有しない点検担当を`atk run-skill --args inspect agent-toolkit:process-loop`で起動する。
  点検担当は`agent-toolkit:process-loop/references/periodic-inspection.md`に従い、異常があれば追加指示として統括へ届け、無ければ何も届けない。
- 登録対象ごとに`atk wi check-alerts --periodic`を定期に実行し、保存されたAWIをnew_workの項目で届ける。
  間隔は`--alert-interval`（既定1800秒）、停止は`--no-alerts`で指定する。
- 交代の時点で、前区間の振り返りとして`atk run-skill --args batch agent-toolkit:review-session`を背景で起動する。
  排他と処理済み位置はbatchが持ち、振り返りの完了を交代の条件にしない。

## 継続中の公開と更新

dotfilesへの公開は、process-wiの公開工程の「独立した公開単位」に従う。
その時点のベースブランチを通常どおりpushし、pushしたcommitのCIをバックグラウンドで確認する。
公開中に統合した変更は次のpushに入れる。
dotfiles以外で統合済みの変更に`urgent`のWIが含まれる時は、汎用の期限を待たずに公開を始める。
統合完了の返却でこれが分かった時点で公開へ進め、次の定期通知を待たない。
それ以外は、publishの項目が汎用の期限への到達を示した時か、プロジェクトの通常の公開・リリースの時機に公開を始める。
10件は1レーン分の上限、2時間30分は公開開始を3時間以内にする値である。
公開担当は公開を始める時に、pushとCI検収のコマンドの時間上限と呼び出し回数から通常時の所要時間上限を合成して既存の検証記録へ残し、同じ公開単位に含めるリリースと配布があればその所要も見込む。
上限の無い段階が残る場合は、有限の実行手段を選ぶか、保証範囲を未確定として報告する。
待機の継続・分割の判断は、publish-changesのCI待機（「待機の起動と回収」）と同じ基準で引き継ぐ。
未検証の変更を期限のために公開せず、外部待ちで期限を守れない場合は、期限・阻害・次の確認時機を未達事項として保存する。

公開済みの変更がリリース先で待ち続けないよう、release_checkの項目ごとにプロジェクトが定める周期でリリースの要否を判定する。
dotfilesは、次の公開単位が無くてもプロジェクトの`release-dotfiles`スキル「developとmasterのリリース運用」に従って判定する。
判定結果に、比較した両ブランチのOID、`master`未反映の最古の`develop`のcommitと日時、経過時間、6時間の期限、CIの結果、公開担当が記録したユーザーへの影響と判断の根拠、次の動作・判定時機・担当を示す。
dotfiles以外のリリース周期と実施条件は各プロジェクトの規定に従い、新着の受け入れや同じ会話での継続を理由にリリースを遅らせない。

同じ会話への規範・プラグインの反映だけではホストの実行バイナリは更新されない。
交代の後に、更新で切り替える対象のバージョンとMCPの接続を後任で確かめる。
交代を使えないホスト（`unsupported`）では、更新後に`apply_runtime_changes`など既存の反映手段を使い、強制終了しない。
実際の停止・再開を観測できない場合は、バージョンの取り込みを保証済みと扱わず、阻害と未完了の工程を上流へ返す。
利用上限・予約なしの異常終了の復旧や、通常終了の所有解放は変更しない。

## 中断と終了

- `abort`による中断要求の通知かユーザーの中断を受けたら、新たな対象の選定を止め、書き込み担当と公開の結果を回収し、未達の工程を記録して完了報告後に終了する。
  終了時に続ける範囲はユーザーの明示した指示と`agent-toolkit:process-wi/references/process-wi-publishing-execution.md`「完了報告と終了」の中断時の扱いで決める。
  未commitの成果を持つレーン担当には、終了の前にWIごとの退避を指示する。
  WIと変更の対応を知るのはレーン担当であり、レーン単位にまとめると再開する担当が各WIの成果を推定し直すためである。
  - レーン担当は、WIごとに本文へ`WI: <ファイル名>`の行を持つ一時commitを作る。
    hookの診断で通常のcommitが止まる時は、commit-changesの「hookの打ち切りと退避の復元」の形で退避する。
  - 1つの変更を複数のWIに分けられない時は共有の一時commitにまとめ、WIごとに属するファイル（とハンク）と共有する他のWIを引き継ぎ記録へ書く。
  - 各WIの本文へ追記する再開記録には、そのWIの一時commitのOID（共有なら共有commitとそのWIに属するファイル）を書き、レーン全体の退避だけを指す記録にしない。
    語と欄はレーン担当の引き継ぎ記録（`agent-toolkit:work-contract/references/continuing-work.md`「引き継ぎ記録」）と同じものを使う。
  - 一時commitの`WI:`行は`adopt`の対応commitの検索に当たるため、再開した担当は統合の前に一時commitを通常のcommitへまとめ直す。
  - レーン担当が応答せず分割を頼めない時だけ、統括が退避をレーン担当の後任へ指示し、再開記録に「WIとの対応は未確定」と書いて、再開する担当の最初の工程として対応の確定を残す。
- `completion_report: true`を付けた完了報告と、その後の`atk agents-exit-session`による通常終了は、`--once`の単回実行、`abort`、ユーザーの中断の時だけ行う。
  単回実行は、進められる対象が1つも無くなった時点で完了報告して終了する。
- 統括のモデルを変更する操作は、操作時の承認を経てから交代で適用する。
- 再開時は候補・認可・検証・操作結果を読み戻し、成功した公開と保存を再利用して未完了工程から進める。
- ユーザーが手動で予約した再開（`atk wi process-loop resume`）でのClaude Codeは会話IDを指定する。
  起動元が事前に同じ会話を圧縮し、統括は復元通知に従って保存済みの記録を読む。
  圧縮だけが失敗・時間切れした場合、起動元は記録を残して圧縮なしで同じ会話を再開する。
  元の会話の停止を確かめられない場合は再開せず、同じIDの再開操作を案内する。
- 追加指示、中断、手動再開の操作は `atk wi process-loop --help` を参照する。

## 外部制御とモデル・effort

| 対象 | 制御できる範囲 | 設定が決まる時点 |
| --- | --- | --- |
| process-loop | `abort`は新規起動を止め、現在の全実行の終了後に常駐を止める要求。`abort`と未消費の`instruct`は稼働中の巡回会話へ次のツール実行後の通知として届き、即時停止ではない。`instruct`は本文を届けた時点で消費し、未配送なら次の実起動へ渡す。`resume`・`resume-cancel`は次回再開の予約と取消、`status`は中断・指示・予約の表示 | 新規統括の起動前に候補設定を読み直して可用性を判定する。同じ会話の再開は登録済みのmodel・effortを使う |
| run-skill | 再開指定はRUN_IDを受け取る。実行中の会話へ指示を送る引数と、再開時のmodel・effortの上書き引数は持たない | 新規実行で候補を解決する。明示再開と利用上限後の再開は元のmodel・effortを使う |
| agents_server通常委譲 | `send_message`・`kill`でturnを制御する。ユーザーと直上の委譲元は`atk agents effort up\|down [session_id]`で1段ずつ変更できる（通常起動の`task`・`delegate`だけ。軽量起動、統括、対話中のメインは対象外） | `start`で候補を選ぶ。modelは保持し、更新したeffortを同じ会話の次turnへ適用する。ユーザーが変更した場合はturn終了後に1回自動で再開する |
| ユーザーが直接操作する対話中のメイン | 各ホストの入力・設定操作を使う。統括用ランチャーによる変更可否の保証は無い | 起動引数・ホスト設定・会話内の操作による |

`send_message`は`session_id`と自由文の`prompt`、または宣言済みの`instruction`と`extra_params`を受け付け、model・effortの変更引数は持たない。
定型指示には任意の`supplement`を添えられる。
補足単独や自由文との併用は未配送のまま拒否する。
設定の保存を稼働中turnへの反映と取り違えず、次の新規起動と同じ会話の再開を分けて提案する。

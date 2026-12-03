# セッション状態ファイルとフラグ：Function hooksの終了要求

各状態の共通の設計、生存期間、排他、継承は`docs/development/internals-session-state-common.md`にある。
定期再確認の通常回収の判定は`docs/development/internals-session-state-function-hooks-recheck.md`にある。
利用上限とサーバー側の一時的なAPIエラーによる中断の再開予約は`docs/development/internals-session-state-function-hooks-limits.md`にある。
バックグラウンド待機の共有状態と再起動は`docs/development/internals-session-state-function-hooks-compaction.md`にある。

## Function hooksの終了要求

Claude Codeが会話イベントのハンドラーを登録するために読み込むプラグインモジュールを、Function hooks module（以下「mod」）と呼ぶ。
このmodと、Python側のCLIおよびStop hookは、同じセッションIDの読み込み目印（マーカー）と終了要求を共有する。
配置場所は`.claude/agent-toolkit-function-hooks/`ディレクトリとする。
親ディレクトリは絶対パス指定の`CLAUDE_CONFIG_DIR`、未設定時は`HOME`、さらに未設定時は`USERPROFILE`とし、Python側の一時ディレクトリ解決ロジックは使用しない。
このディレクトリ内に`marker-{session_id}.txt`と`request-{session_id}.txt`を配置する。
セッションIDとして受理するのは英数字、アンダースコア、ハイフンのみとする。

`session.start`の発火時に読み込み目印へ`ready`を書き込み、終了要求ファイルを`consumed`に初期化する。
Python側は、目印が`ready`であり、かつファイルの更新時刻が現在のClaude Codeプロセス起動時刻より後である場合に限り、終了要求ファイルへ`requested`を書き込んで`exit_requested`を返す。
`turn.complete`はメインエージェントのターンでのみこの値を読み取り、値を`consumed`へ書き換えて`/exit`をキューへ投入する。
目印がない場合やCodexでは、対話CLIプロセスを従来どおり終了させる。
予約の消費は次のCLIの実起動が担当し、終了コマンドは予約を保持する。

`/exit`はセッション限りの未完了タスクが残ると確認画面を表示するため、`turn.complete`は`/exit`を投入する直前に、`durable`が真ではないcronタスクを削除する。
タスク一覧の取得と削除は`$.tool.check`が`allow`の場合だけ行い、削除に失敗しても`/exit`は投入する。
終了要求は、セッションが配下の作業と結果を回収してから送る。

process-loopの統括と`atk run-skill`が起動したセッションでは、定期再確認の通常回収と同じ範囲のtaskを、メインエージェントが最終ターンを閉じる前にも削除する。
手順は`agent-toolkit/skills/host-claude-code/SKILL.md`「ターンの終え方」、経緯は`docs/development/design-hooks-periodic-recheck.md`にある。

無進捗のStop判定は警告にとどまり、終了要求は発行しない。
終了要求が`requested`か特定PIDへの終了要求として成立した場合、そのStop hookの応答は停止の通知だけになる。
Stop内部で発行した終了要求は終了要求ファイルで管理し、`turn.complete`で消費する。

通常のSessionEndでは、現行セッションの読み込み目印、終了要求、定期再確認の判定結果、および再開要求の記録ファイルを保持したまま、保持期限を過ぎた他セッションの古いファイルを回収する。
定期再確認の判定は`docs/development/internals-session-state-function-hooks-recheck.md`に従う。
終了理由が`clear`の場合はこれらの現行セッションのファイルも削除する。
保持期限の管理とファイル回収処理は`agents_exit_session.sweep_function_hook_files`が担当する。
各ファイルに保存する文字列は、用途ごとに定めた固定値に限る。

## 会話内操作のリクエストと再開

MCP・設定hookとmodは、`ui-request-{session_id}-{リクエストID}.txt`と`ui-response-{session_id}-{リクエストID}.txt`で期限付きのリクエストと応答を交換する。
これらは`ui-requests/{セッションIDのASCII和を64で割った余りの2桁hex}/`へ置き、終了目印など過去会話の状態をポーリングの列挙対象から分離する。
分割先は固定64ディレクトリに限り、リクエスト・応答ファイルには既存の保持期限による回収も適用する。
Python側がリクエストをatomicに保存し、modが同じリクエストIDの描画・予約・観測結果を書く。
同期リクエストは呼び出し元がfinallyで両ファイルを回収し、非同期観測は応答後、未処理のリクエストは期限後に`_common/function_hook_requests.py`が回収する。
許可判定用の対話APIは`$.session.surfaces()`が返す対話画面の種別・稼働中のソフトウェアのバージョン・実効autoModeを取得し、承認要求と実入力の一致を確認する側へ結果を渡す。

`restart-{session_id}.txt`はmodが所有する1回限りの再開印である。
背景waitの停止後、またはprocess-loopの再起動時に、`phase: pending`、操作の識別子、停止したwaitのID・commandをJSONで保存する。
SessionStartは送信に入る直前に`submitting`へ進め、ホストが本文を受理した時だけ`resumed`にする。
ホストが`drop`を返した時は同じ予約を`pending`へ戻す。
送信が例外で終わるなど受理が不明な時は自動続行を再送せず、modが同じ記録の所在を案内する。
通常終了では保持し、clearと期限切れ回収は既存の`sweep_function_hook_files`へ統合する。
modの会話状態には描画本文・処理済みID・バックグラウンド待機・反映予約を置き、稼働中の会話の再読み込みを越える寿命をホストへ委ねる。
反映はコマンドの実行結果と通知の状態を分けて記録する。
通知が未送出か、ホストが`drop`を返した場合は、反映コマンドを繰り返さず結果だけを再送できる。
受理不明の結果は記録から案内し、自動では再送しない。
これらのmodの記録に子の通知や終了結果は含めない。
正式後任による子の回収は`agent-toolkit:delegate/references/delegation-waiting.md`「待機手段の選択」の`collect_handoff`に従う。
会話状態と`$.ui.place`で置いた行は、会話の終了・`/clear`・`/resume`・`/branch`で初期化される。
切替後にも読み返す本文は、transcriptに残るツール入力から描く。

Code Modeの通常awaitでは、内側Bashの`tool_use_id`を圧縮の待機識別に使う。
設定PreToolUseが`repl_`付きBashの開始を、PostToolUse・PostToolUseFailureが終了を同じリクエスト形式でmodへ渡す。
この待機は`replExpiresAt`を持ち、TaskStopとStopの`background_tasks`一覧による回収から除く。
外側REPLのtask IDとの対応は作らない。
REPL内のツール呼び出しは実行中のセッション記録にまだ無い場合がある（[観測と再検証](audit-records-hooks-protocol.md#agent-toolkitskillshost-claude-codeskillmdcode-modeでのツールの探索と実行結果の回収2026年11月25日)）。
後続のhookは直前の呼び出しをセッション記録だけから判定しない。
期限はBashの`timeout`（省略時は`BASH_DEFAULT_TIMEOUT_MS`、未設定時120000ms）に5秒を加える。
modは期限の単発タイマーを置き、再読み込み後も再設定するため、Postが届かなくても期限後は圧縮候補から外れる。

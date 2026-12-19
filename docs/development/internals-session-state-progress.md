# セッション状態ファイルとフラグ：[振り返り](../../agent-toolkit/skills/review-session-batch/references/batch-state.md)・モード系

各状態の共通の設計、生存期間、排他、継承は`docs/development/internals-session-state-common.md`にある。

## [振り返り](../../agent-toolkit/skills/review-session-batch/references/batch-state.md)・モード系

### 振り返りとモードの状態

- batch準備結果の`partial_analysis`: 欠測を明示した部分分析。
  省略時false。
  既存manifestとreviewedへ欠測・回復情報を保持し、`observed_through_line`は末尾欠測を含む物理境界（省略時`through_line`）を表す。
  `bundle_scope_path`は永続scopeへ移管する前の生成元（省略時`scope_path`）を表し、同期後の既存回収に使う。
  確定条件と単発の厳格契約は`docs/development/design-session-review-startup.md`「batchの共有状態」に集約する
- `add_awi_skill_invoked`: add-awi-by-userを起動した会話の履歴。
  `session_title.observe_skill`、両ホストの明示的なスキル入力、メインのスキル本文の全文取得が、既存のhook状態へ真を記録する。
  投入完了や表示タイトルの変更では保持し、`session_review.auto_start_due`が生存する会話の履歴を読んで起動を判定する。
  生存する相談会話だけが自動起動の抑止対象で、手動batchは従来の条件を使う。
  生存する相談会話の履歴は期限切れ回収でも保持し、会話が閉じれば通常の回収条件へ戻す。
  状態ファイルの回収・clear・継承は共通設計に従う
- `AGENT_TOOLKIT_WEEKLY_SLOT`: run-skill→子セッションの週枠の回の識別子（`<作業>@<日曜の日付>`）。
  `atk wi add`が結果のUWIの`weekly_slot`へ記録する（`design-session-review-startup.md`「週枠による週次の起動」）
- `AGENT_TOOLKIT_SESSION_REVIEW_LAUNCH`: hook→run-skill試行ID。
  `session-review/launches/`のID別JSON/logは起動元・プロセス同一性・診断・状態を持つ。
  `starting`=未受付、`accepted`=manifest移管、`settled`=正常終了/見送り、`notified`=次SessionStart通知済み。
  受付前終了を一度通知。
  実行中・未報告失敗以外は30日後sweepで回収
- `process_wi_skill_invoked`: 作業`process-wi`か、会話の中で回す`process-loop`の実行中を示す。
  UserPromptSubmit（ユーザーの名指し）と、SessionStart（`atk run-skill`の起動入力）が記録、`atk agents-exit-session`の機械可読応答で偽へ戻す。
  セッション終了まで保持する

## 進捗の点検系

- `progress_self_check`: `_hooks/progress_self_check.py`が、呼出主体（`agent_id`、なければ`main`）ごとに初回観測の`started_at`と最後に送達した観測の`last_notified_at`をepoch秒で保持する。
  PostToolUseとUserPromptSubmitが`update_state`で読み書きし、初回観測は記録だけにする。
  実発話・機械注入・PostToolUseを区別せず、前回の通知か、同じ内容のため省いた最後の点検から1800秒以上たった最初の観測で`source="progress-self-check"`の通知を生成する。
  Claude Codeメインでタスク完了通知（`<task-notification>`）から始まるターンでは、背景の`atk agents wait`の待機上限（保持期間1hで1740秒）に合わせて期日を60秒早める。
  同じ主体の並列生成は120秒の予約で抑止する。
  フックの応答を書き出してから同じ予約を送達済みにし、書き出しに失敗した予約は解く。
  通知の時刻は点検を実施した証拠にしない。
  `started_at`と`last_notified_at`のリセットはなく、生存期間はセッション状態ファイルと同一とする。
  圧縮のSessionStartでは、時刻は保ったまま、この通知の同文抑止の記録（`notice_fingerprints`のうち`progress_self_check|<主体>|`で始まる鍵）だけを消す。
- `process_wi_change_notifications`: 新着WIの即時通知で使う索引の版・回答待ち・通知済み識別子を保持する。
  新着を通知する場合は応答の書き出し後に版と識別子を保存し、未送達なら同じ版を次の呼び出しで再試行する。
  古い受領は同じ処理範囲の通知済み識別子に加えても、より新しい索引の版を上書きしない。
- `throughput_report_notified_at`: `_hooks/delivered_repost_gate.py`が、報告の不足を案内する対象とした最新の点検時刻をepoch秒で保持する。
  送信前とStopで共有し、案内をまだ出していない場合も同じ点検で新たに登録しない。
- `deferred_stop_notices`: Claude CodeのメインのStopで見つけた助言を種類ごとに高々1件保持する。
  `throughput`は報告の不足項目で、次の進捗点検通知か送信前に取り出す。
  `language`は言語の助言が必要なことだけを表し、回答本文は保持しない。
  次のツール呼び出し・実発話のhookでモデル向けに取り出す。
  取り出した助言を排他更新で消し、空になれば欄も消す。
- `new_wi_notice_snapshot`: 各受信主体に最後に届けた、通常の新着WIの確定した識別子の集合を保持する。
  進捗点検（`_hooks/progress_self_check.py`）は集合が変わらなければ件数だけを示し、追加があれば代表1件と照会方法を示す。
  消失だけでも集合が変われば照会方法を示す（残り0件なら件数だけ）。
  取り込み前のマージ用AWIの全件案内には適用しない。
  回答済みで未着手の新着UWIは通常の新着と分け、単回実行でも点検と圧縮後の復元時に件数・代表1件・照会コマンドを届ける。
  `notice.record_delivery`が最終出力への採用時に前の集合を置き換える。
  部分確認で通常の新着が見つかったときは、確認した件数と代表1件を示す。
  確定済みの集合は置き換えない。
  集合を取得できないときは未確認を示し、確認済みの0件とは区別する。
  通知が採用されなかったときも集合を更新しない。
  この集合は表示だけに使い、公開可否の判定には使わない。
- agents_serverの負荷の告知: セッション状態には持たない。
  process-loopのスーパーバイザー（`_atk/loop/supervisor.py`の`_load_notice`）は、オーケストレーターを他の契機で起こすときだけ現役世代の負荷区間を読む（`_common/service_load.py`の`read_current`）。
  `Window.exceeded_metrics`が超過を示す区間（過大と0イベントで過大）があれば、伝言に1行添える。
  過大でない区間（正常、過大でない0イベント）、未計測の区間、世代交代は知らせず、負荷の告知だけではオーケストレーターを起こさない。
  読み位置はスーパーバイザーの`state.json`の`load_seen`（世代と起動識別子ごとの最大の区間番号）で、配送が確定したときだけ進める。
  オーケストレーターは伝言の照会コマンド（`atk run-script progress-check-detail -- --category service_load ...`）で区間の内訳を読む。

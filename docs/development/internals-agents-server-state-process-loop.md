# agents_serverの共有状態と読み書きの担当：process-loopとレーン

## process-loopとレーン

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| ホストsessionの活動記録（`session-activity/`配下の会話別記録） | `session-activity/`配下 | `_common/session_activity.py` | 保存先、作成・更新・削除の主体と契機は`docs/development/internals-session-state-activity.md`が定める |
| 独立したWI投入の受付・移管票・実行結果 | `wi-submit/requests/<request_id>.json`と`wi-submit/runs/<run_id>/` | `atk wi submit --show`、既存SessionStart/SessionEndの再観測、process-loopの対象別結果の受付票検証 | `_atk/wi/submit.py`。自己完結した要求を原子的に保存し、独立したスーパーバイザーのPID世代と所有移管、finishの要求別処置、失敗時の再開AWIの保存を対応付ける。未完了を保持し、完了だけを30日後に回収する。製品worktree・process-loopの所有を引き継がない |
| Git統合と計画保存・WI終了の進行 | `lanes/<リポジトリ・統合先の識別子>/<割当識別子>.json`の`integration`セクション | `atk lane integrate`、および回収可否の判定処理 | `_atk/lane.py`。Git統合の進行状況と成功した最終化処理の記録を保存し、失敗時には残りの工程のみを再開できるようにする。最終化処理の最初のステップを開始する前に確定値（統合後HEADの短縮OID、完了時刻、レーン稼働秒数）を生成して統合状態へ保存し、最初に受け付けた`lane_started_at`を登録の最上位へ保存する（再開時に再生成しない）。すべての最終化処理と、対象ファイル群および統合状態の整合性確認が成功した段階で統合完了を記録する。rebase対応表はmanaged-temp内に保存され、レーン回収後も同一の保持期限内であれば参照できる |
| 計画の保存と同期の照合 | レーンの統合記録にある`plan_saves`と、同レーンの統合ディレクトリ内の`plan-saves/` | `atk lane integrate`の再開 | 統合CLIが入力とその保存操作を記録し、子の`wi-processing-lists commit`が保存先・本体と付属記録の指紋・ローカルcommitを記録する。再開時は保存証拠とprivate-notesのローカル・リモートを照合する。証拠はレーンの実行記録とともに回収する |
| 独立WI投入の利用上限待ちの表示 | `wi-submit/waits/<run_id>.json` | 投入元の会話のClaude Code statusLine（`rust/claude-statusline`）。同じrunの`wi-submit/runs/<run_id>/run.json`の`wait`が`reason: usage_limit`で、その`id`（待機ごとの識別子）が投影の`id`と一致する間だけ、解除までの時間を表示する | `_atk/wi/submit_progress.py` が待機開始時に投影を保存し、再開時に消す。スーパーバイザーも実行のやり直し・終了時と実行記録の回収時に消す。CLIは投影を読まない |

`_common/session_parents.py`と`_common/session_activity.py`は、前述のセッション登録簿を読み取り、保存されている委譲元情報やプロセス識別情報を参照してアクティビティを判定する。
MCPサーバーの`SessionState`やセッション登録簿自体の更新は、これら両モジュールの担当外である。

レーンの登録は、同じ`state_dir`配下の`lanes/<リポジトリ・統合先の識別子>/`に割当ごとに配置し、持ち主の会話に依らない（[design-storage-shared-resources.md](design-storage-shared-resources.md)）。
`_atk/lane.py`が作成、同じ割当識別子での再利用、回収を管理する。
回収結果は期限付きのmanaged-tempへ置き、登録の置き場所には残さない。
レーン管理側は、`_common/session_registry.py`の`resolve`による解決結果（実行中かどうかとcwd）を通じてセッション登録簿を読み取るのみにとどめ、状態の更新や終了登録はMCPサーバー側が担う。
回収された結果データは専用worktree外のmanaged-tempへ保存され、既存の保持期限ポリシーに従って破棄される。
なお、未解決のリソース登録は破棄せず保持し、回収処理が削除するのは解決済みのレーン登録のみとする。

## process-loopのスーパーバイザー

`atk wi process-loop run`のスーパーバイザーの記録は、state_dirの`process-loop/supervisor/`に置く。
書き手はスーパーバイザーの1プロセスだけで、`run.lock`をプロセスの寿命の間保持する。
設計は[LLMのオーケストレーターへのprocess-loopの作り直しの設計記録](design-process-loop-llm-orchestrator.md)にある。
旧スケジューラーの記録（`process-loop/`直下の`events.jsonl`など）は、起動時に`state.json`の`scheduler_id`だけを移して消す。
保持期間と片付けの対象は設計記録の「記録の保持」にある。

| 状態 | 保存先 | 読む主体と更新する主体・寿命 |
| --- | --- | --- |
| 稼働の記録 | `runner.json`、`run.lock` | スーパーバイザーが起動時にPIDとプロセス識別を書く。`status`はプロセス識別の生存で稼働を判定し、`run.lock`は取らない |
| スーパーバイザーの会話ID・今のオーケストレーター・未配送の伝言 | `state.json` | スーパーバイザーだけが書く。待機記録から取り込んだ位置（`ingested`）、安定したIDを持つ未配送の項目（`pending`。担当の終了とユーザーの伝言）、交代の求め、起動の試行番号と失敗とみなした試行（`abandoned`）、歴代のオーケストレーターの一覧（`orchestrators`。世代、会話ID、開始の時刻、理由、前任）、定期の仕事の期日の起点（`periodic_origin`）、一覧を刈り込んだ境界（`orchestrators_pruned_until`）、旧スケジューラーのID（`legacy_scheduler_id`）、配達を確かめた続けて守る指示（`kept`。ID、本文、受付と発話の時刻）、今のオーケストレーターへの送信が失敗し続けている最初の時刻（`send_failed_since`）、停止の上限による休止の期限（`failure_pause_until`）、会話の状態を持つagents_serverの管理領域（`service_scope`。最初の起動で記録し、以後は子の`atk`へ`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`で渡す。通常領域は`normal`）を持つ。歴代の一覧は採用と同じ1回の保存で書き、次の世代へ替わってから7日で刈り込む。process-loop画面と`wi-stage-costs`が読む。項目はオーケストレーターの受理が確定した時だけ消し、重複して届くことはある。`status`・`handoff`・`exec`が今のオーケストレーターを読む |
| 担当の終了の本文の写し | `events/<連番>.md` | スーパーバイザーが待機記録の行を取り込む時に写す。待機記録が畳まれた後もオーケストレーターが本文を読める。最終更新から7日で消す（未配達の項目が指す本文は残す） |
| ユーザーの伝言 | `inbox/*.json`、取り込んだ後は`inbox/sent/` | `tell`が1件1ファイルで書く。欄は指示の本文（`text`）、送り手の注記（`note`）、発話の時刻（`said_at`）、続けて守るか（`keep`）、置き換える伝言のID（`replaces`）、取り消しなら対象のID（`release`）である。`tell`は`inbox/`と`inbox/sent/`から存在しないIDと取り消し済みのIDを判定する。スーパーバイザーは取り込んだ時に移し、未配達の対象の取り消し・置き換えは配達せずに取り下げ、取り下げた置き換えが指していた配達済みの指示の取り消しも項目にする |
| 交代の求めと引き継ぎ | `handoff.json`、`handoffs/<オーケストレーターの会話ID>.md` | オーケストレーターの`handoff`が書き、スーパーバイザーが後任を起動した後に消す。引き継ぎのファイルは残し、後任への伝言に所在を添える |
| 停止の求め・止まった理由 | `stop.json`、`stopped.json` | `stop`が求めを書き、スーパーバイザーが止まる時に消す。オーケストレーターが1時間に3回止まった時はスーパーバイザーが理由と再開予定（`resume_at`）を書いて起動を休み、休止を終えた時と起動し直した時に消す。`status`が示す |
| オーケストレーターの起動の要求と作業契約 | `launch/`、`contract.md` | スーパーバイザーが要求IDで1回だけ起動する記録（`launches.py`）。作業契約は固定の目的・制約と`kept`の節「有効なユーザーの指示」から書き、`kept`が変わるたびに書き直す。オーケストレーターの作業ディレクトリは`work/` |

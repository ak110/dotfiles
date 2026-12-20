# agents_serverの共有状態と読み書きの担当：process-loopとレーン

## process-loopとレーン

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| ホストsessionの活動記録（`session-activity/`配下の会話別記録） | `session-activity/`配下 | `_common/session_activity.py` | 保存先、作成・更新・削除の主体と契機は`docs/development/internals-session-state-activity.md`が定める |
| Git統合と計画保存・WI終了の進行 | `lanes/<リポジトリ・統合先の識別子>/<割当識別子>.json`の`integration`セクション | `atk lane integrate`、および回収可否の判定処理 | `_atk/lane.py`。Git統合の進行状況と成功した最終化処理の記録を保存し、失敗時には残りの工程のみを再開できるようにする。最終化処理の最初のステップを開始する前に確定値（統合後HEADの短縮OID、完了時刻、レーン稼働秒数）を生成して統合状態へ保存し、最初に受け付けた`lane_started_at`を登録の最上位へ保存する（再開時に再生成しない）。すべての最終化処理と、対象ファイル群および統合状態の整合性確認が成功した段階で統合完了を記録する。rebase対応表はmanaged-temp内に保存され、レーン回収後も同一の保持期限内であれば参照できる |
| 計画の保存と同期の照合 | レーンの統合記録にある`plan_saves`と、同レーンの統合ディレクトリ内の`plan-saves/` | `atk lane integrate`の再開 | 統合CLIが入力とその保存操作を記録し、子の`wi-processing-lists commit`が保存先・本体と付属記録の指紋・ローカルcommitを記録する。再開時は保存証拠とprivate-notesのローカル・リモートを照合する。証拠はレーンの実行記録とともに回収する |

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
| スーパーバイザーの会話ID・今のオーケストレーター・未配送の伝言 | `state.json` | スーパーバイザーだけが書く。待機記録から取り込んだ位置（`ingested`）、安定したIDを持つ未配送の項目（`pending`。担当の終了とユーザーの伝言）、交代の求め、起動の試行番号と失敗とみなした試行（`abandoned`）、歴代のオーケストレーターの一覧（`orchestrators`。世代、会話ID、開始の時刻、理由、前任）、定期の仕事の期日の起点（`periodic_origin`）、通知で取り込んだ報告ファイルのパスの直近50件（`reported`。同じ報告を指すだけの終了の判定に使う）、一覧を刈り込んだ境界（`orchestrators_pruned_until`）、旧スケジューラーのID（`legacy_scheduler_id`）、配達を確かめた続けて守る指示（`kept`。ID、本文、受付と発話の時刻）、共有の受付で印の判定が済んだ伝言の名前（`messages_done`。印から7日で刈り込む）、今のオーケストレーターへの送信が失敗し続けている最初の時刻（`send_failed_since`）、失敗が続く操作（`failure_streaks`。下の行）、利用枠による起動の待機をsystemdのjournalに残るスーパーバイザーの標準出力へ書いたときの外したengineの組（`launch_wait_engines`。同じ組の間は書き直さず、起動できたら消す）、停止の上限による休止の期限（`failure_pause_until`）と、原因が利用上限の時の原因と復旧の見込み（`failure_pause_cause`）、数えた停止のうち利用上限に起因するもの（`limit_stops`）、会話の状態を持つagents_serverの管理領域（`service_scope`。最初の起動で記録し、以後は子の`atk`へ`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`で渡す。通常領域は`normal`）を持つ。歴代の一覧は採用と同じ1回の保存で書き、次の世代へ替わってから7日で刈り込む。process-loop画面と`wi-stage-costs`が読む。項目はオーケストレーターの受理が確定したときだけ消す。受理が不明な滞留通知を含む送信は`_merge_wait_replay_due`の条件で同じ宛先・配送ID・本文のまま一度だけ再提出する。重複して届くことはある。`status`・`handoff`・`exec`が今のオーケストレーターを読む |
| 失敗が続く操作 | `state.json`の`failure_streaks` | スーパーバイザーが、オーケストレーターの起動・起動照会・状態の照会・停止、監査役の起動照会、オーケストレーターへの送信、点検の想定外の例外ごとに、照合用の理由、最初と最後の失敗の時刻、止んだとみなすまでの時間（`stale_after`）、表示名・理由を出すか・打てる手、journalへの記録と通知の有無を書く。同じ理由が30分続いたらjournalに書き、稼働中なら伝言で知らせ、不在の時と、オーケストレーターの起動・起動照会・停止の失敗ではUWIの提案IDと保存名を記録する。利用上限に起因する停止（`supervisor_limits.cause`）ではjournalにだけ書く。後の休止が利用上限に起因すると扱えなければ、最初の失敗からの時間で通知する（engineや復旧の見込みだけが変わっても通知しない。条件は[設計](design-process-loop-llm-orchestrator.md)の「Web Push」）。他の操作の失敗を通知済みの間は通知しない。成功か、最後の失敗から`stale_after`を過ぎたら止んだとみなす（`supervisor_streaks.alive`。操作ごとの値は同じモジュールで導く）。続く失敗は表示の項目が変わった時と60秒ごとにだけ保存する。復旧時は`recovered_failures`へ提案IDと保存名を移し、未回答のUWIを終了するまで点検で照合する。 |
| 担当の終了の本文のコピー | `events/<連番>.md` | スーパーバイザーが待機記録の行を取り込むときにコピーする。待機記録が畳まれた後もオーケストレーターが本文を読める。最終更新から7日で消す（未配達の項目が指す本文は残す） |
| 定期の仕事のコマンドの実行 | `commands/<仕事>-<起動時刻>.json`・`.process`・`.log`、`commands/dotfiles-mismatch`、`state.json`の`periodic_runs` | スーパーバイザーが子を起動してプロセス識別を書き、子が結果を書く。渡す結果の本文は`events/`へ写す。4,096バイトを超えると要約と全文を読む理由を渡す。`state.json`の`delivered_queue`はキューと取り込み待ち別の前回配送値で、受理した時だけ更新する。`dotfiles-mismatch`は、更新しても稼働版が一致しなかった公開候補で、次の更新で除く。最終更新から7日で消す |
| ユーザーの伝言 | private-notesの`process-loop/messages/<名前>.json`と`process-loop/marks/<名前>/<種類>-<スーパーバイザーの会話ID>.json`（状態ディレクトリの外） | `tell`が伝言を1件1ファイルで書いてpushする。欄は指示の本文（`text`）、送り手の注記（`note`）、発話の時刻（`said_at`）、宛先（`to`）、続けて守るか（`keep`）、期限（`until`）、置き換える伝言のID（`replaces`）、取り消しなら対象のID（`release`）、受付の時刻（`at`）で、注記だけの伝言は`text`を持たない。`tell`は取得し直した受付と手元の`kept`から存在しないIDと取り消し済みのIDを判定する。宛先の指定があれば該当する場所だけが配達（`delivered`）か取り下げ（`withdrawn`）の印をpushする。1回限りの伝言はpush済みの履歴で最初の印で決める。ただし、その取り消し・置き換えの配達先は、対象を遡って最初に受け取ったスーパーバイザーを優先する。続けて守る指示とその取り消し・置き換えは各スーパーバイザーが自分の印で判定する。判定済みの伝言は`state.json`の`messages_done`に残す。取り消し・置き換えの対象が未配達ならその対象を取り下げ、取り下げた置き換えが指していた配達済みの指示の取り消しも項目にする。受付と印のファイルは消さない。旧受付箱（状態ディレクトリの`supervisor/inbox/`）はスーパーバイザーが起動時に消す |
| 交代の求めと引き継ぎ | `handoff.json`、`handoffs/<オーケストレーターの会話ID>.md` | オーケストレーターの`handoff`が書き、スーパーバイザーが後任を起動した後に消す。全文を後任の起動の依頼に載せる。引き継ぎのファイルは残し、後任への最初の伝言に所在を添える |
| 停止の求め・止まった理由 | `stop.json`、`stopped.json` | `stop`が求めを書き、スーパーバイザーが止まるときに消す。オーケストレーターが1時間に3回止まったときはスーパーバイザーが理由と再開予定（`resume_at`）を書いて起動を休み、休止を終えた時と起動し直したときに消す。`status`が示す |
| オーケストレーターの起動の要求と作業契約 | `launch/`、`contract.md` | スーパーバイザーが要求IDで1回だけ起動する記録（`launches.py`）。作業契約は固定の目的・制約と`kept`の節「有効なユーザーの指示」から書き、`kept`が変わるたびに書き直す。オーケストレーターの作業ディレクトリは`work/` |

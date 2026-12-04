# agents_serverの共有状態と読み書きの担当：process-loopとレーン

## process-loopとレーン

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| ホストsessionの活動記録（`session-activity/`配下の会話別記録） | `session-activity/`配下 | `_common/session_activity.py` | 保存先、作成・更新・削除の主体と契機は`docs/development/internals-session-state-activity.md`が定める |
| 独立したWI投入の受付・移管票・実行結果 | `wi-submit/requests/<request_id>.json`と`wi-submit/runs/<run_id>/` | `atk wi submit --show`、既存SessionStart/SessionEndの再観測、process-loopの対象別結果の受付票検証 | `_atk/wi/submit.py`。自己完結した要求を原子的に保存し、独立監督のPID世代と所有移管、finishの要求別処置、run-skillの報告同期を対応付ける。未完了・未報告を保持し、完了・同期済みだけを30日後に回収する。製品worktree・process-loopの所有を引き継がない |
| Git統合と計画保存・WI終了の進行 | `lanes/<所有session>/<lane>.json`の`integration`セクション | `atk lane integrate`、および回収可否の判定処理 | `_atk/lane.py`。Git統合の進行状況と成功した最終化処理の記録を保存し、失敗時には残りの工程のみを再開できるようにする。最終化処理の最初のステップを開始する前に確定値（統合後HEADの短縮OID、完了時刻、レーン稼働秒数）を生成して統合状態へ保存し、最初に受け付けた`lane_started_at`を登録の最上位へ保存する（再開時に再生成しない）。すべての最終化処理と、対象ファイル群および統合状態の整合性確認が成功した段階で統合完了を記録する。rebase対応表はmanaged-temp内に保存され、レーン回収後も同一の保持期限内であれば参照できる |
| 計画の保存と同期の照合 | レーンの統合記録にある`plan_saves`と、同レーンの統合ディレクトリ内の`plan-saves/` | `atk lane integrate`の再開 | 統合CLIが入力とその保存操作を記録し、子の`wi-processing-lists commit`が保存先・本体と付属記録の指紋・ローカルcommitを記録する。再開時は保存証拠とprivate-notesのローカル・リモートを照合する。証拠はレーンの実行記録とともに回収する |

`_common/session_parents.py`と`_common/session_activity.py`は、前述のセッション登録簿を読み取り、保存されている委譲元情報やプロセス識別情報を参照してアクティビティを判定する。
MCPサーバーの`SessionState`やセッション登録簿自体の更新は、これら両モジュールの担当外である。

レーンリソースの所有登録や回収結果への参照情報は、同じ`state_dir`配下の`lanes/<所有session>/`に個別に配置する。
`_atk/lane.py`が作成、明示的な再利用、回収を管理する。
通常の巡回では統括が終了前に同じ回収処理を使い、異常終了で残った資源は次の統括が判定する。
レーン管理側は、`_common/session_registry.py`の`resolve`による解決結果（実行中かどうかとcwd）を通じてセッション登録簿を読み取るのみにとどめ、状態の更新や終了登録はMCPサーバー側が担う。
回収された結果データは専用worktree外のmanaged-tempへ保存され、既存の保持期限ポリシーに従って破棄される。
なお、未解決のリソース登録は破棄せず保持し、回収処理が削除するのは解決済みのレーン登録のみとする。

## 常駐スケジューラー

`atk wi process-loop run`の状態は、state_dirの`process-loop/`にまとめる。
書き手はスケジューラーの1プロセスだけで、`run.lock`をプロセスの寿命の間保持する。
形と遷移は[常駐スケジューラーの設計記録](design-process-loop-headless.md)、保持と差分は[移行と検証](design-process-loop-headless-migration.md#s2で決めたこと)にある。

| 状態 | 保存先 | 読む主体と更新する主体・寿命 |
| --- | --- | --- |
| 記録と写し | `events.jsonl`、`state.json`、`base.json`、退避した`events-<seq>.jsonl` | `_atk/loop/store.py`が追記・畳み込み・退避をする。`status`は写しと記録を読んで照合する。退避は8MBごと、退避した記録は30日で消す。冪等キーは退避をまたいで30日引き継ぐ |
| 受付箱と処置 | `inbox/<request_id>.json`、`requests/<request_id>.json`、`responses/<request_id>.json` | serveが受付箱へ排他作成し（`request_id`は画面の送信ごとの`client_key`から決まり、同じ識別子は置き直さない）、スケジューラーが読み終えたら`requests/`へ移す。受付箱のファイルは出所を持たず、取り込む時に受付箱の経路から`origin`を決める。serveは3つを突き合わせて画面に出す。取り込んだ要求と処置はスケジューラーが書き、30日で消す。形の誤った要求は`.invalid`と`.error`へ移す |
| 進捗報告 | `reports/<report_id>.json` | スケジューラーが状態から組んで書き、serve（S3）と`status`が読む。30日で消す |
| 判断の入出力 | `judgments/<judgment_id>/` | スケジューラーが`input.json`と起動の記録`launch.json`（PID・起動時刻・起動の識別）を書き、判断担当が`decision-submit`で`result.json`を書く。`atk run-skill`は自分の実行の結果を検証した時だけ、起動の識別と結果を組にした`confirmed.json`を書き、スケジューラーはそれだけを回収する。`run.log`は`atk run-skill`の出力、`wi-<n>.md`は`submit_wi`で投入した本文である。判断中でないものは7日で消す |
| レーンの入力 | `lanes/<lane_id>/`（`selection.yaml`、`work-contract.md`、`start-<作用ID>.json`） | レーンの作成でスケジューラーが作り直し、`atk lane create`・`lane delete`と担当が読む。番号ごとに1つで、同じ番号のレーンの作成で置き換わる |
| 担当の終了の読み位置と待機の子 | `cursor.json`、`wait.log` | スケジューラーが待機記録（`agents-server/<scheduler_id>/wait-results/root.json/journal.jsonl`）を読んだ位置を書く。`wait.log`は直近の`atk agents wait`の出力で、起動のたびに置き換える |
| レーンの報告 | state_dirの`lanes/<scheduler_id>/reports/` | 担当が`atk lane report`で書き、スケジューラーが読む。スケジューラーが30日で消す |
| 稼働の記録 | `runner.json`、`run.lock` | スケジューラーが起動時と周期ごとにPID・プロセス識別・時刻・バージョンを書く。`status`とserveはプロセス識別の生存で稼働を判定し、`run.lock`は取らない |

## 再開予約と追加指示

巡回用CLIは対話セッションを起動し、対象別の候補・選定・処置と検収はセッション側の記録へ保つ。

| 状態 | 保存先 | 読む主体と更新する主体・寿命 |
| --- | --- | --- |
| 次回再開予約 | state_dirの`process-wi-resume.json`と同名stemの`.lock` | `process_loop_control.py`のresume/cancelが保存・置換・取消し、statusと常駐が読む。予約・abort操作と、Claude Codeの圧縮開始から実Popenまでを同じ有限ロックで排他する。実起動成功だけが世代一致の予約を消費し、圧縮だけが失敗した時も予約を保って起動へ進む。準備・更新・実起動の失敗や中断では予約を保持する |
| 次回の追加指示 | state_dirの`process-wi-instructions.v1`、旧本文の`process-wi-instructions`、共通の`process-wi-instructions.lock` | `process_loop_log.py`は本文と出所を組にして保持し、旧本文は出所不明として読む。追加・取消と取り出しは共通の有限ロック内で処理する。次回起動はPopen成功時、稼働中の通知・待機は本文を取り出した時に消費する |
| picker等で選択した実ID/cwdと所有確定のACK | managed-tempの`startup-identity-*`配下 | 起動側がnonce・所有PID世代と応答先を既存SessionStart入力へ載せ、hookが実ID/cwdを返す。起動側が選択対象の所有・manifestを確定してACKする。hookは所有側の生存と120秒期限を確認し、実行の保護と7日保持に従う |
| 非対話Codex/Antigravityの実IDを含むJSON出力 | managed-tempの`process-loop-stream-*`配下 | `process_loop_cli_monitor.py`が通常ファイルへstdoutを保存し、既存のinit/thread.started解析で実IDを取得する。読み取り用FDは別に開き、パイプのEOF待ちや読取スレッドを追加しない。出力の保存先をworkerログへ渡し、7日保持に従う |

追加指示の取り出しは、共通ロックの内側で従来と現行の保管ファイルを`process-wi-instructions.pending`へ移す。
途中のエラーや実起動前のプロセス終了後には、`status`と次の取り出しが通常の保管と未確定の分を合わせて読む。
消費の確定は未確定のディレクトリを1回の名前変更で対象から外す。
名前変更に失敗した時、通知・待機では本文を返さず保持し、Popen成功を観測済みなら配送済みの印を置いて再配送から外す。
Popen後に起動元が終了するなど消費を確定できなかった場合は再配送され得る。
再送を試す前に受領と稼働中のプロセスを確かめる。

統括はセッション終了前のレーン検収で、integration.phaseが`finalized`のものだけを完了として受理する。
`git-integrated`は後処理が残る中間状態として保持する。
対象ごとの結果と残工程は統括が検収して完了報告に書き、ファイルへは保存しない（[登録全体のAWI処理の結果と終了](../../agent-toolkit/skills/process-wi/references/orchestration.md)）。
レーン管理が登録簿へ書く権限は追加せず、process-loopが起動・観測する本体CLIの公開と、agents_serverの委譲turnの公開を区別する。

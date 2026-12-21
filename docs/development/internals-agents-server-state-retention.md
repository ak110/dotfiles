# agents_serverの共有状態と読み書きの担当：配布物保持と掃引

## 配布物保持と掃引

共有serviceは保持plugin rootのleaseを持ち、診断supervisorは依存環境の使用lockを保持する。
接続ごとの転送が終わっても共有serviceのleaseを解放しない。
サービスが終了した後、起動ランチャーは自分のleaseを解放し、他の利用がない保持領域を回収する。
旧世代は担当会話、受入中の要求、保存ACK前イベント、raw資源がすべてなくなるまで保持し、期限だけで停止しない。
`service_generations.py`は退出した自世代だけをretiredにし、配布物が消失した世代や同じcheckoutの古い世代のready JSON・stderr・登録を回収する。
固定の起動・公開・世代lockは保持する。
既存セッション・未回収結果・復旧記録の掃引条件は以下を維持する。
資源と世代の保持は[管理サービス設計の「寿命と初回移行の境界」](design-agents-server-service.md#寿命と初回移行の境界)を参照する。

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| 子Claudeがreloadする固定plugin入力 | セッションのmanaged-tempの`claude-plugin-input-<一意な値>/agent-toolkit` | そのSDK接続のClaude CLI | `claude_plugins.py`が[再読み込み](internals-agents-server-state-backends.md#claude接続のプラグイン再読み込み)時に固定入力を差し替える |
| 保持した配布物を使用するプロセス | `plugin-root-leases/<保持領域の識別子>-<pid>.json`および領域ごとの`.lock` | 配布物の起動側、ならびにmanaged-tempの回収・掃引処理 | `_common/plugin_root_leases.py`。起動側プロセスが領域パス、PID、プロセス作成時刻を登録し、読み取り側は同一領域のファイルロック下でプロセスの生存を確認する。終了済みプロセスの使用記録を除外し、情報取得不能な記録や使用中の実体ディレクトリを保護する。使用登録と回収処理でロックを共有するのは、生存確認と新規登録の合間に実体ディレクトリが削除されるのを防ぐためである。なお、`atk`の自動掃引処理だけはロック取得を待たず、競合した領域の処理をスキップして次回に回す。掃引処理は、記録されたプロセスが存在しない使用記録と従来の使用記録`capability-<pid>.json`、対応する使用記録がなく取得できる`.lock`も削除する。ロックの取得側は取得後に同じファイルを保持していることを確かめ、削除されていれば取り直す。取得後のロック再検査をしない実装の生存を示す`capability-<pid>.json`（生存中か状態を取得できないもの）が残る間は`.lock`を削除しない |
| 同じ配布元・バージョンから共有する完成済み配布物 | managed-tempの保持領域直下の`.agent-toolkit-plugin-root.json` | `_agents_server/plugin_root.py`による起動・再利用処理 | 配布物をコピーして配置する起動側プロセスが、配布元・バージョン・ルートディレクトリ名を保存する。内部MCPもこの完成済みの実体を共有し、回収側は前述の使用中リース記録を確認して安全に回収する |
| 従来の方式で会話へ割り当てた保存領域の参照 | `managed-temp/.sessions/<session_idのSHA-256>`および会話別の`.lock` | `_atk/managed_temp/creation.py`によるセッションのmanaged-temp解決処理。参照先が一時ルート直下に実在する（シンボリックリンクではない）ディレクトリである場合のみ、その旧パスを再利用する | 新しいバージョンでは作成や更新を行わない。`_atk/managed_temp/sweep.py`が、参照先ディレクトリが存在せず、かつ会話別ロックを非ブロッキングで取得できた参照ファイルのみを個別に回収・削除する |
| 従来方式の登録簿とcleanupロック | `managed-temp/`直下の登録簿JSON、`.consuming-`が付いた消費中の一時ファイル、および`.json.cleanup.lock` | 旧バージョンのプロセス、および掃引処理 | 新しいバージョンでは作成しない。掃引処理で、対象データおよび消費中ファイルが存在せず対応ロックを取得できた登録簿と、登録簿および消費中ファイルが存在せずロックを取得できたcleanupロックのみを個別に回収・削除する |
| 前回の掃引を終えた時刻 | `managed-temp/.sweep/last-sweep`（時刻1つだけを持つ単一のファイル） | managed-tempの掃引処理 | `_atk/managed_temp/sweep.py`。前回の掃引から1日が過ぎていない場合は、一覧取得せずに処理を終了する。記録の欠落、破損、未来の時刻では掃引する |

複製元の判定は[claude_plugins.py](../../agent-toolkit/agent_toolkit/_agents_server/claude_plugins.py)の `_published_directory_install` と `ClaudePluginReloader` を参照する。
agents_serverのMCP起動定義はCLIを起動したサーバーが保持する配布物へ固定し、Python実行基盤とskill/modsの入力は別々に更新できる。

| 対象 | モジュール |
| --- | --- |
| 保持期限切れ状態のクリーンアップ（掃引） | `shared_sweep.py` |

使用記録（リース情報）が存在しない保持領域を回収する際、`_common/plugin_root_leases.py`はOS上のプロセスの起動引数も確認し、領域を絶対パスで直接参照する生存プロセスがあれば保持する。
また、旧形式・新形式のいずれであっても、リース登録が完了する前に保持先ディレクトリを直接参照する公開MCPランチャーを保護する。
新規に保持領域を作成する際は`agents-server-plugin-root-shared`というプレフィックスを使用し、旧形式との一覧互換性や完了マーカーの仕様を維持する。
実体は消さず、最終使用（完成markerの更新時刻）から1日（`managed_temp.PLUGIN_ROOT_MAX_AGE_SECONDS`）を超えた後に日次の掃引が回収する。
完成markerの更新時刻は、使用記録の登録と、実体の`atk`の起動（`atk.mark_plugin_copy_use`）で進む。
担当は起動したサーバーの世代より長く生き、起動本文が指す実体を使い続けるためである。
同じ配布元・バージョン・内容（`service_distribution.content_digest`）の起動は同じ実体を共有する。
更新前の版は使用記録のない実体を終了時や1時間の猶予で回収するため、PIDを持たない記録（`<領域のキー>-retained.json`）を置いて使用中と判定させる。
新しい版はこの記録を使用と数えず、実体が消えた後に記録を回収する。
強制終了で解放処理を実行できなかった場合は、日次または容量不足時の掃引で終了済みの使用記録を外して再判定する。
容量不足時は、完成マーカーと実体を確認できた未使用の複製を、通常の保持期限前でも既存の空き容量回復の条件で回収する。

## 保持期限と掃引の対象

`notices`および`hosts`配下の共有ファイルは、保持期限が経過した後に各書き込み主体が削除できる。

MCP起動時とSessionEndの掃引は、最終更新から7日を超える通常のルート、登録簿、計測記録を対象にする。
MCP起動時の掃引は状態ファイルの書き手の有効化で行い、共有サービスの書き手（`ServiceStatusWriter`）も有効化で同じ掃引だけを行う（状態ファイルはハブの書き手が書くため、有効化で消さない）。
どちらの掃引もホストで1日1回に限り、`_common/interval_gate.py`が`sweeps/agents-server-activation`（MCP起動時）と`sweeps/session-end`（SessionEnd）へ記録した前回から1日が過ぎていない起動・終了では掃引を省く。
使い終えたロックも同じ掃引で消す。
登録簿のない7日超の`sessions/.locks/<session_id>.lock`と、同じIDの結果と登録簿のない7日超の`results/.<id>.claim.lock`・`results/<id>.publish.lock`が対象で、待たずに取得できたときだけ消す。
結果のロックは、会話のディレクトリが動いていて丸ごと消えないときもファイルごとに消す。
`lane-run`の工程の記録`<状態ディレクトリ>/lane-runs/`は、レーンを回収した後も費用を数えるために残し、次の`lane-run`の起動時に30日を過ぎたものを消す（`_atk/lane_run.py`）。
レーンの記録の置き場所`<状態ディレクトリ>/lanes/`も同じ掃引で片付ける（`_atk/lane_records.py`の`sweep`。`atk lane delete`も回収の後に呼ぶ）。
登録のないロック（待たずに取得できたものだけ）、以前の回収結果の索引`cleanup-result.json`、登録のない`<lane>-integration/`と報告、空になった置き場所を、期限を待たずに消す。
登録簿の有無で書き手の生存を判定できないため、`wait-locks/`と`hosts/`の記録はこの掃引の対象にしない。
`registry_index.pending_session_ids`が解決する未完了・所有者停止による中断・再開予約と、未回収結果は保持する。
これらの会話と親の登録簿・会話別managed-tempも保護し、依頼と復旧記録を期限だけで失わせない。
終了・回収後は通常の掃引へ戻す。
一時領域（`managed-temp`）では自動再開対象（現行`process-loop`オーケストレーター・未完了`run-skill`）と、後任が参照する領域以外の終了済み自動起動領域を早期回収する。
回収期限は自動起動の`session-*`・`work-contract-*`・完了済み`review-batch-*`が1時間（`AUTOMATED_SESSION_MAX_AGE_SECONDS`）である。
終了済みの自動起動セッションの`hook-sessions`状態JSONは1日（`AUTOMATED_STATE_MAX_AGE_SECONDS`）で回収する。
現在のルートは保持し、compactionのJSONLとロックは対で回収する。
撤去したCodexの自動resetの記録先`codex-auto-reset`は、`_common/session_layout.py`の予約名のまま実セッションの列挙と期限掃引から除く。
個別の削除失敗は診断へ記録し、他の対象とサーバーの処理を続ける。

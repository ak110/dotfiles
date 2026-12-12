# agents_serverの共有状態と読み書きの担当：バックエンド固有の接続とAPI状態

## バックエンド固有の接続とAPI状態

共有サービスでは`_common/runtime_environment.py`の`CallerContext`が呼び出し元の環境・cwd・親settingsを非永続で保持する。
本書の会話contextは、共有サービスが委譲元の会話ID（親）ごとに持つ管理状態（`_agents_server/service_context.py`の`Conversation`）を指し、その会話の`CallerContext`と委譲先の管理を含む。
会話の隔離にはbackend生成、設定解決、非同期タスクとfile operationへの明示的な束縛を使い、`os.environ`は保持する。
同じ会話はcontextを引き継ぎ、別会話の認証・設定・クレジット不足の観測とは分離する。
不足値は同じ呼び出し元から再提供を受け取り、認証値は世代登録・ログ・再開情報への保存対象から除外する。
制御所有の移譲後もraw SDK・App Serverは元世代の資源とし、新世代が生イベントを解釈する。
子・バックグラウンドタスクが終了した次の本来入力で通常releaseし、新しい接続のresumeへ移る。
資源の定義と移譲は[管理サービス設計の「受付・状態writer・実行資源の移譲」](design-agents-server-service.md#受付状態writer実行資源の移譲)を参照する。

### Claude接続のプラグイン再読み込み

Claude接続を引き継ぐときは、新世代でCLIの起動入力を作り直さない。
元世代が監視を続け、現行の所有タスクはSDKのイベント列から変更を受け取る。
引き継ぎ時は元世代の未反映状態も読み、移譲前に受領済みの変更を処理する。
世代間通信に失敗した場合は、現行の所有タスクは直前に確認した参照先と未処理の印を保つ。
次に再読み込みを処理できるときの動作は、元資源で起きたことによって異なる。

| 元資源で起きたこと | CLIの入力と次の処理 |
| --- | --- |
| 再読み込みの要求が届かなかった | 元資源の未処理の印が残る。次の要求で更新を実行する |
| 新版を適用した後に応答を失った | CLIは既に新版を読んでいる。次の要求では適用済みの参照先を取り直すだけで、切り替えを繰り返さない |
| 元資源で切替または応答の検証が失敗した | 切り替えていた固定入力のディレクトリを直前の内容に戻す。CLIに旧版を再度読み込ませる操作ではないため、ディレクトリを見ただけではCLIが読み込んでいるバージョンを確定できない。元資源の失敗ログを確認し、原因を取り除いてから改めて更新する |

この連携を持たない旧接続はプラグイン入力を保ち、子とバックグラウンドタスクが終了した後の通常の接続再開から新しい方式を使う。

再読み込みはCLIが`idle`を報告した時か、CLIから状態の報告がなく直前のターンを終えたときに行う。
後者には同じ接続で次の入力を受けられる状態も含む。
応答の照合には、CLIに渡したすべての明示入力の解決済みパスを使う。
次のプロンプトで案内する参照先は、複製を使うときは適用済み世代（`claude-plugin-input-…/generation-…`）、使わないときは先頭の明示入力である。
複製を使うときにCLIへ渡す固定入力（`claude-plugin-input-…/agent-toolkit`）は、世代を切り替えても変えない。
複製を作る条件と回収の時機は[配布物保持と掃引](internals-agents-server-state-retention.md#配布物保持と掃引)を参照する。

### 接続とAPI状態

保存済みCodex会話の再開では、`codex.py`が`thread/resume`の送信前に`hosts`索引を公開する。
子MCPの起動時に直接親を確定し、その親が起動した孫を復旧候補へ戻すためである。

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| Claudeのプラグイン入力・未反映通知・監視 | 実際のCLIを起動した側の`ClaudePluginReloader` | 現行のセッション所有タスクは、SDK資源を介して適用済みの参照先を受け取る | 現行の所有タスクが[再読み込みの条件](#claude接続のプラグイン再読み込み)を確かめ、SDK資源の所有タスクが直列に実行する。応答に期待した名前・版・パスがあり、エラーが0件のときだけ反映済みにする。監視と複製の回収はSDK資源の終了に合わせる |
| Codex会話の選択済みprovider ID、通常サブスクのprovider IDと検証済みの会話状態生成元`codex_state_provider`（provider IDの種別`credits`・`payg`は現在の`codex_credits_provider`・`codex_payg_provider`との一致で判定する。process-loopのCodexオーケストレーターも選んだprovider IDを登録簿へ保存する） | `SessionState`、リソース解放時の`SessionResumeState`、および既存セッション登録簿内の内部再開情報 | Codexバックエンド、およびManagerの復元処理（公開用の状態、レスポンス、通知、結果の射影データからは読み取らない） | Codexバックエンドが接続先を確定し、新規開始時および互換性を確認した再開時のみ生成元を確定する。所有MCPサーバーはリソース解放済みの記録にもこれを保存し、既存の7日間掃引処理に委ねる。認証情報は保存しない |
| Claude会話の役割（`orchestrator`・`delegate`）、選択済みの接続（`credits`・`payg`・`subscription`・`inherit`。種別を区別する前に保存した`api`は再開時にクレジットのenvファイルとの一致で`credits`か`payg`へ読み替える）とAPI接続の共有設定への参照（`atk-env:`とJSON配列`[共有ファイルの絶対パス, 設定キー]`。旧記録はenvファイルの絶対パス） | `SessionState`の`claude_role`・`claude_connection`・`claude_api_env_file`、`SessionResumeState`、およびセッション登録簿の内部再開情報 | Claudeバックエンド、Managerの復元処理、およびprocess-loop再開時の可用性判定 | 接続方式はClaudeバックエンドが起動時および切り替え時に確定し、所有MCPサーバーが保存する。process-loopのオーケストレーターも自身の役割と接続方式を登録する。新規セッションは役割別の既定順に期間配分・利用許可・残高不足の観測を反映した実効順に従って選択され、再開時には保存済みの接続方式を使用する（その種別が現在の接続順から外れた場合だけ先頭の利用可能な候補へ移す）。利用上限到達によってサブスクリプションからAPI接続へ切り替えた委譲先は、`claude_subscription_retry_at`をメモリー上でのみ保持し、指定時刻を過ぎた最初のプロンプト追送や自動再開のタイミングで、使用順でサブスクリプションが現在の種別より前にあればサブスクリプション接続へと戻す。接続設定を持たない環境で起動した`inherit`会話は、接続を管理しない間は親環境の設定と通常の認証情報を維持する。共有設定のenv項目は各起動時に直接読み取り、登録簿や公開状態へ値を複製・保存しない |
| Claude起動別の合成settings | `<状態ディレクトリ>/agents-server/<ルートsession識別子>/claude-settings/settings-<一意な値>.json`（ルート識別子を受け取らない直接構築時は`settings-<一意な値>`をルート名として使用） | その起動のClaude CLI | Claudeバックエンドは親の設定形式によらず、実行ユーザーだけが読み書きできる起動別ファイルを渡す。Windowsでは親から継承しないDACLを作成時に設定し、確認できない場合は内容を書かない。起動側は接続終了時・起動失敗時・依存確認の終了時に自身のファイルを回収する |
| APIクレジットの残高不足の観測時刻（Claude・Codex） | MCPサーバーのメモリー（`_agents_server/api_credits.py`。`time.monotonic()`の値） | 新しい委譲先の使用順を決めるClaude・Codexバックエンド | 同じMCPサーバーの各バックエンドが`credits`接続のturnの残高不足で記録する。観測から1時間（`CREDIT_SHORTAGE_TTL_SECONDS`）以内に起動する同じエンジンの委譲先では、`credits`候補を使用順の後ろへ回す（候補からは外さない）。オーケストレーターの接続順は変えない。接続順の判定に使う時刻をファイルへ永続化せず、期限切れかサーバーのプロセスの終了で通常の接続順に戻る。接続を保たないCLIの委譲元は子が終わるたびに会話contextが回収されるため、回収した会話の観測は期限まで同じ会話IDの次の会話contextへ引き継ぐ（`_agents_server/service_context.py`）。表示用には別途、エンジンごとの最新の壁時計の観測時刻だけを利用枠の観測DBの値の表に保存する。保存はイベントループの外で行い、接続切替はその完了を待たない。CLIは保存時刻を履歴として示す。会話がメモリー上の観測を失っても履歴は残るため、CLIは個々の会話の現在の接続順を示さない。エラーの本文は保存しない |
| engineの可用性を理由に除外した候補（解除待ちの対象のClaude利用上限は記録せず、利用枠の種類を区別する前に記録した理由`429`のClaude候補は読み込み時に除外の根拠から外す） | `<状態ディレクトリ>/unavailable-candidates.json` | 起動候補リストを解決するMCPサーバーと、除外中の候補を示すprocess-loop画面 | その状態ディレクトリを共有する各MCPサーバー（ファイルロックを取得した上で読み書きする） |
| Claude・Codex・agyの利用枠、消費ペース、Codexの正式readで得た付随情報 | `<状態ディレクトリ>/usage-observations.sqlite3`と`usage-observations.lock` | `config usage`、利用枠画面（agyを除く）、Codexの週次枠の取り置き、agyの起動前の除外 | `usage_refresh.py`が公式読み取り・通知を正規化し、`_common/usage_observation.py`が排他して保存する。履歴は30日・最新10000件、最終状態は10000窓まで。Codexの付随情報は最新256環境まで。定期確認は同じ接続で確認したアカウント・契約・枠・設定の予測だけを読む |
| 単一の期限付き一時設定、利用枠の取得キャッシュ、Claudeの付随情報 | `<状態ディレクトリ>/usage-settings.json`と同stemの`.lock`・`.refresh.lock` | 設定解決・`config usage`・`usage_refresh.py` | 設定CLIが一時上書きを、観測処理が付随情報と5分の取得キャッシュを保存する。付随情報は最新256環境まで。期限後は現行の通常設定へ戻る。認証の値は保存せず、元の資格情報を参照する |

利用枠のJSONからSQLiteへの移行は、SQLiteへ対応した処理が初めて書き込むときに行う。
`usage-observations.lock`から`usage-settings.lock`の順で取得し、履歴とCodex付随情報のDBへの保存を終えてから、`usage-observations.json`を切替マーカーへ原子的に置き換える。
中断後に切替マーカーがなければ旧JSONを読み、マーカーがあればDBを読む。
同じ状態ディレクトリを使うプロセスに同じ判定を適用する。
切替前に、同じ状態ディレクトリで利用枠のJSONを使うCLIと常駐プロセスを停止する。
CLIと常駐サービスを更新し、利用枠を観測する処理を止めたまま常駐サービスを再起動する。
実際に稼働する常駐プロセスと今後使うCLIのバージョンを確認し、どちらも利用枠のSQLite保存に対応してから初回の書き込みを行う。
切替後は、利用枠のJSONを使うバージョンで表示と履歴の書き込みが失敗する。
従来の処理が`usage-settings.json`へCodexの付随情報を書いても、SQLiteを使う処理はその情報を読まない。

| 対象 | モジュール |
| --- | --- |
| Claude起動時の設定合成と所有ファイルの回収 | `claude_settings.py` |
| 除外候補の記録管理 | `_common/unavailable_candidates.py` |
| 記録済みの除外理由から候補を除外するかの判定 | `_atk/candidate_exclusions.py` |

除外候補の記録は起動の種類（`launch_kind`）ごとに分けて持つ。
種類をまたいで共有しない理由は、記録の書き込み元が`StartCandidateUnavailable`（起動前の環境不成立）だけで、Codexの利用上限は記録せず（`codex_quota_exclusion`）起動のたびに先頭候補を試し直すためである。
利用上限による除外は、起動後の切り替えを含めて記録を介さない。
起動時に失敗した場合は候補ループがその場で次の候補へ進み、起動後に失敗した場合は`wait`が除外する候補を引数で渡して同じ依頼を起動し直す。
そのため種類間で記録を共有しても、起動の往復は減らない。
最初のturnが利用上限で失敗し、モデル出力も作業もないsessionは、`configuredModelChanged`の引き継ぎ失敗にせず、同じ依頼を次の候補で起動し直す。
作業の有無は`SessionState.has_started_work`で判定する。
次のどれかがあれば作業ありとする。

- モデル出力（Codexはツール実行とファイル変更の項目を含み、入力と圧縮の項目を除く）
- 2回目以降のturn
- 差分、計画、追送
- バックグラウンドタスク、子session

起動の待ち時間内に失敗した場合は`start`の候補ループが、`running`を返した後に失敗した場合は`wait`が切り替える。
後者は元のsessionを破棄し、新しいsessionの結果の`excluded_candidates`に、元の候補と`usageLimitExceeded`（Claudeは`429:<利用枠の種類>`）を載せる。
切り替える候補がないか起動に失敗した場合と、作業のあるsessionは、従来どおり引き継ぎの失敗で返す。

Codex CLIは、stdio経由のMCPサーバーへ親環境の変数を限定して渡す。
渡されるのは、Codexの既定の許可リストにある変数、`env_vars`に列挙された変数のうち親環境に値が存在するもの、および`env`で明示された値に限られる。
外側の`agents_server`は、`thread/start`や`thread/resume`の`config.mcp_servers.agents_server`に対して、`env`経由でルートセッション識別子と書き込み主体識別子を渡し、`env_vars`経由で保存先・公開設定・プロキシ設定の環境変数名を渡す。
対象の変数名と除外条件は`agent_toolkit/_common/mcp_environment.py`で管理されている。
静的な配布設定には`environment_variable_names`を使い、内部MCPの開始・再開時には`runtime_environment_variable_names`を使う。
静的な変数集合には、認証・接続先・モデル設定、保存先、通信、ロケール、keyring接続などの公開名が含まれ、実行元の環境に関わらず共通して適用される。
公開設定である`AGENT_TOOLKIT_CONFIG_`から始まる変数名は、`_atk/config_settings.py`の`config_environment_variable_names`が現行の変更可能キーから作って返す。
動的な変数集合は、実際の親環境の全変数から、起動元の会話・端末・プロセスのコンテキストと上流で継承禁止とされた変数を除外して生成する。
除外判定は大文字・小文字を区別せずに行うが、名前にTOKENやKEYが含まれるという理由だけで認証用の変数を除外しない。
miseの設定、信頼状態、インストール先、キャッシュの場所は、`MISE_CONFIG_DIR`、`MISE_STATE_DIR`、`MISE_DATA_DIR`、`MISE_CACHE_DIR`の公開変数名で引き継がれる。
これにより、XDG環境変数が変更された場合でも、呼び出し元が選択したmiseの配置先や信頼設定がそのまま維持される。
Codex向けプラグイン設定の生成処理（`pytools/_internal/codex_plugin_manifests.py`）も、この集合を`agents_server`と`pyfltr`の`env_vars`に反映する。
配布設定は変数名の一覧のみを保持するため、子プロセスに実際に渡るのは親環境で値が設定されている変数だけである。
なお、`env_vars`を持つのはCodex向けの設定のみであり、Claude向けの`.mcp.json`やAgent Plugins向けの`mcp.json`は従来の形式を維持する。
通常起動、再開、多段委譲のいずれの場合でも、呼び出し元が選択した設定、キュー、および状態の名前空間を引き継ぐ。
ただし、ownerと状態書き込み主体は各起動時に明示された値を優先する。
外側の静的なMCP境界で既に欠落した未知の変数は、内側から復元せず、親プロセスや認証ファイルを再読み込みして補うこともしない。
`atk`自身のuv同期先はランチャー側で固定されているため、子プロセスには呼び出し元の`UV_PROJECT_ENVIRONMENT`の値（未設定の場合は未設定である状態）をそのまま戻す。
委譲先CLIや、process-loop・run-skillが起動する最上位の会話に対しては、起動元の会話・端末・プロセスのコンテキストを継承させない。
このコンテキスト除去処理は`_common/mcp_environment.py`の`strip_conversation_context`に集約されている。
MCPサーバーの環境整備や、`atk wi`のall-reposでのManager生成、`_atk/orchestrator.py`の`child_env`で使用される。
除去対象の名前は、内部MCPの`env_vars`と同じ`_NON_INHERITABLE_NAMES`で定義されており、すべてのバックエンドがこの整備済み環境を継承する。
ルート、書き込み主体、委譲元の記録情報、および引き継ぎ記録先のパスは、除去前の環境変数から確定し、各バックエンドが明示するownerや委譲フラグは除去後の環境に設定する。
起動区分を示すフラグ（`AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND`）も同様に除去後に設定する。
Claudeバックエンドでは全起動区分でSDKのenvに設定する。
CodexバックエンドではセッションごとのApp Serverの子環境に対して、開始時の起動区分と再開時の`SessionState.launch_kind`を設定する（モデル一覧や`thread/read`の問い合わせ用App Serverからは除外する）。
委譲先フックはこの値を参照して軽量起動かどうかを判別する。
Claudeの`inherit`接続の場合でも同様に会話コンテキストの除去を適用し、認証や接続設定は通常の継承ルールに従う。
この除去の根拠は次の観測で、一次記録はリポジトリ外にある。
2026年10月16日の調査は、Claude Code 2.1.301のstdio MCP起動処理が自身の環境と`CLAUDE_CODE_SESSION_ID`を渡すことを確かめた。
同じ調査で、Claude Agent SDK 0.2.165が`os.environ`から`CLAUDECODE`だけを除き、`options.env`を上書きで合成することも確かめた。
クラウド実行環境の委譲先ではremote変数の継承と識別子の重複を観測したが、`CLAUDE_CODE_POST_FOR_SESSION_INGRESS_V2`だけの切り分けは行っていない。
2026年10月18日のClaude Code 2.1.302の観測は実MCPへ環境を明示して起動したもので、ホスト自身によるstdio環境の注入は直接再観測していない。
再検証は専用の状態ディレクトリを使い、`CLAUDE_CODE_SESSION_ID`・`CLAUDE_CODE_REMOTE`・`CLAUDE_CODE_REMOTE_SESSION_ID`・`CLAUDE_CODE_POST_FOR_SESSION_INGRESS_V2`を与える。
値は順に任意のUUID、`true`、`cse_`で始まる値、`true`とする。
この環境の実MCPへClaude engineの`start`を2件並行して送る。
起動応答の識別子を互いと親について比べ、`show`と`atk agents wait`の回収件数・終了コードを記録し、重複を除去する前の実装の重複と回収1件を対照にする。
同じ入力と並行起動は`_agents_server/manager_identity_test.py`の`test_parallel_claude_delegates_get_distinct_session_ids`が偽のClaude clientで再現する。
環境除去の単体の再検証は`_common/mcp_environment_test.py`と`_atk/orchestrator_test.py`で行う。
Claude経由で共通の登録前の重複判定は同じ`manager_identity_test.py`の`test_start_rejects_duplicate_session_id`が確かめる。
このテストが起動するのは偽のClaude clientだけである。
Codexの既存threadの拒否は`codex_test.py`の`test_start_rejects_existing_thread_before_alias_and_client_registration`で確かめる。
Antigravityの既存会話の拒否は`antigravity_test.py`の`test_duplicate_conversation_keeps_event_log_and_allows_explicit_resume`で確かめる。

API失敗状態は、すべてMCPサーバーの`SessionState`を基準（正）として管理し、同一の書き込み主体が状態ファイルへ反映（射影）する。
対象となるのは、Claudeの合成assistantメッセージや`SystemMessage(api_retry)`、Codexの`willRetry: true`による再試行中状態、ならびに過負荷（`serverOverloaded`）に伴う自動継続待ちの`api_error`である。
過負荷待機中の記録は、待機を予定したCodexバックエンドの終了処理が作成し、MCPサーバーが継続ターンを送信した時点で削除する。
待機の予定時刻や連鎖回数はMCPサーバーのメモリー内でのみ管理し、状態ファイルへは`api_error`の形式でのみ反映する。
なお、API失敗時の合成メッセージは最終アクティビティ時刻を更新せず、状態ファイルの変更通知のみを発行する。
`show`、`list`や各種CLIは共通のアクティビティ射影データから失敗の経過時間を算出し、その後の正常なassistantメッセージを受信した時点でエラー記録を削除する。
Claudeの`api_retry`では、`error`の種別、`error_status`、および受信時刻に`retry_delay_ms`を加算したUTCの`retry_at`を記録し、同一通知が繰り返された場合でも`attempt`の値を`count`として保持する。
Codexの再試行通知では、同一thread・ターン内の`codexErrorInfo`の種別と、存在する場合は`httpStatusCode`を記録し、後続のモデル応答やターンの終了時に削除する。
また`retry_at`も共通の公開項目として反映する。
生のエラーメッセージ本文は共有状態への保存対象から除く。

Claude CodeのWeekly limit（週間制限）や5時間上限の解除待ち状態についても、MCPサーバーの`SessionState`を正として管理する。
Claudeが報告した直近の利用可能枠（`usage_limit`）は、Claudeバックエンドが`RateLimitEvent`から取得して記録し、初期化前に届いた通知もセッション作成時に引き継ぐ。
ターンが待機対象の拒否によって終了した場合、Claudeバックエンドは結果を保留し、`api_error`に種別`usage_limit`、制限種別（`limit_type`）と解除予定時刻（`resets_at`）を記録する。
ターン内で発生した429の`api_retry`についても、直近の`RateLimitEvent`が待機対象の拒否を示していれば、同一の種別・制限種別・解除予定時刻を記録し、解除予定時刻が取得できなければ`retry_at`を用いる。
その後に発生した429以外の再試行は、通常のAPI再試行として処理する。
次回継続の実行時刻と待機回数はメモリー内でのみ管理する。
MCPサーバーの常駐監視処理が予定時刻に該当セッションへ継続リクエストを送信し、正常なモデル出力が得られた時点で利用制限の記録と`api_error`を削除する。
保留中の結果は`auto_resume_deadline`や保持期限の適用対象から除外される。
状態ファイル、`show`、`list`、ならびに各種CLIに対しては、`limit_type`と`resets_at`を`api_error`の公開項目として反映する。
Claudeの週次・5時間の拒否では同じClaudeの別接続を優先し、なければ待つ。
`atk config usage --json`の`allocation.limits`で対象の`engine`の`wait`と`origin`を確認する。
許可の版が一致する判断にその製品の方針があれば`decision`、なければ`initial`となる。
Claudeは`always`（週次・5時間）、Codexの初回は`five-hour`（5時間枠の解除だけを待つ）である。
Claudeからの途中通知についても待機や代替接続への切り替えを評価し、利用枠情報が通知内に含まれていない場合に限り、同一会話・同一起動後の元ログと突き合わせる。
一般的な429や529の一時的エラー記録は、その後の正常なassistant応答によって解除される。
委譲先は許可した接続を期間配分に従って試す。
工程の第一候補が従量課金なら、予算内であれば他の枠より先に試せる。
`claude` CLIで起動するprocess-loopのオーケストレーターは`credits`を除く。
`claude_credits_env`・`claude_payg_env`のどちらも設定しない場合は`inherit`を維持する。
候補順に後続の接続手段が残っている場合は、利用上限への到達またはAPIクレジット不足を検知したタイミングで処理結果を保留し、常駐監視処理が`claude_api_resume_pending`を検知して同一セッションを後続の接続手段で再開する。
この再開予定はメモリー内のみに保持し、選択された接続方式とAPI環境ファイルのパスを既存の内部再開情報へ保存する。
切り替え後の会話は、その後の設定変更・解除やリソース解放を経ても保持された接続方式を継続して使用し、新規セッションは常に候補順の先頭から開始する。
保持した種別が認証の削除や従量課金の週次上限への到達でロールの使用順から外れた場合は、次回ターンや再開時に同一会話を使用順の先頭の利用可能な候補へ移行させる。
利用上限によってサブスクリプションから切り替えられた委譲先に限り、使用順でサブスクリプションが現在の種別より前にあれば、解除予定時刻を過ぎた最初のターン（プロンプト追送や自動再開）で同一会話をサブスクリプションへ戻す。
なお、CLIが自律的に次のターンを開始する可能性がある待機状態（バックグラウンドタスク実行中など）では、実行中のタスクを中断しない。
リソース解放後は復帰すべき時刻情報が失われるため、保存されていた接続方式をそのまま使い続ける。
接続切り替えのログにはセッションIDと利用制限の種類のみを記録し、環境変数の値や切り替えの詳細情報を公開レスポンスや継続指示プロンプトに含めない。

Codexの委譲先は既定で`credits`→`subscription`→`payg`、オーケストレーターは`credits`を除く。
実効順は[役割ごとの接続順](../guide/claude-code-connections.md#役割ごとの接続順)に従い、登録済みのprovider、利用許可、週予算の範囲で期間配分を反映する。
第一候補の`payg`は他の枠が残っていても先に試せる。
委譲先でAPIが受理されなかった場合やサブスクリプションの利用上限に達して使用順の次の候補へ切り替える際も、Claudeと同様の結果保留と常駐監視の仕組みを利用する。
オーケストレーター（`orchestrate`）は会話の中で切り替えない。
`codex_credits_provider`・`codex_payg_provider`のどちらも設定しない場合も、管理下のサブスクリプションには`openai`を使い、利用許可を確認する。
選択されたプロバイダー情報は同一会話の再開処理へ引き継がれ、主接続先の設定変更や利用枠の回復は新規起動に対してのみ適用される。
後続候補の選択は、次回の代替試行時に現在の候補リストから順に行われる。
現在のアカウントの利用可否は永続ファイルには記録せず、新規起動の都度App Serverへ問い合わせて確認する。
自動高速モードでは、接続選択で得た認証情報を使い、足りない読み取りだけを時間と回数を限って試し直す。
現在の実効接続と認証済みワークスペースの組を確認できる場合は、契約の取得に失敗しても、成功時から最長5分か提供終端の早い方まで直前の速度を使える。
この成功値はホストの状態ディレクトリに `codex-fast-success.json` として接続ごとに1件、最大16件保持し、接続とワークスペースはハッシュで照合する。
失効時は再利用できる値を除き、観測時刻だけを同じ保持期間内に残す。
状態ファイルをロックして観測時刻を比較してから置き換え、後から保存に到達した古い観測で失効を取り消さない。
自動判定の高速指定は送信時にも同じ観測時刻を比較し、新しい失効や条件変更があれば通常速度を送る。
書込キューの待機を終えてから照合し、App Serverの入力へ書き込んだ時点でロックを解放する。
移譲されたApp Server仲介がこの照合に対応しない場合は旧形式でリクエストを送り、自動の高速指定だけを通常速度にする。
明示設定による速度指定は旧仲介実装でも変えない。
最後に送ると決めた起動時の速度・理由・出所は別ファイル `codex-fast-start.json` に記録し、設定の表示から読む。
表示用の記録は速度の再判定に使わない。

ユーザー向けのログには候補の診断情報のみを記録する。
ユーザー向けの設定方法、料金、認証、トラブル復旧手順は`docs/guide/codex-guide.md`を参照する。
cold resume（完全停止からの再開）の内部設計は`docs/development/design-agents-server-connections.md`を参照する。
停止状態からの再開前には、`config/read`を実行して有効なプロバイダーを特定する。
Codexバックエンドは、接続切り替え時および過去ログからの再開時に、`thread/read.path`または既存ログの解決から得られるrollout情報を検証して互換性を確認する。
検証対象となる項目は、`session_meta.id`、provider、`response_item`内のcompaction・`encrypted_content`、ならびに`compacted`内の`replacement_history`・`compaction_response_id`である。
暗号化などの不透明なデータ値の内容自体は解釈の対象外とする。
生成元が異なるか判別できない不透明なデータが含まれる場合、あるいはログの欠落や不正が認められる場合は、`threadStateIncompatible`エラーでセッションを終了し、元のログと進捗を保全した上で引き継ぎ手順を案内する。
検証を通過した同一プロバイダーへの通常再開には`codex_state_provider`を使用する。
生成元を示す識別子が存在しない古い移行ログで、選択された接続先と初期`session_meta`のプロバイダーが異なり、かつ不透明なデータが存在する場合は、現在の選択先への再開は行わず、引き継ぎ手順を案内する。

工程別の旧候補列は移行時に一度だけ初回候補に取り込み、以後は`config.json`から読み直さない。
単発の明示指定がなければ、許可の版が一致する期間配分の許可内の候補を使い、その工程に候補がなければ初回候補を使う。
候補と出所は`atk config usage --json`の`stage_models`で確かめる。
古い9段階キーや用途別・エンジン優先順の5キーからの自動移行は2026年11月に撤去し、残ったキーは読み込み時に無視する。

明示的なモデル候補リストから選択されたAPI会話は、API直接接続およびサブスクリプションからの移行のいずれであっても、`stop`の実行や保持期限切れに伴うリソース解放が行われた後、解放済みレコードに保存されている内部再開情報を基に復元される。

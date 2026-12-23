# agents_serverの委譲先が動かない事象の調査

`agents_server`が起動した委譲先が動かない（起動失敗、初期化未到達、無応答、結果の欠落）ときに、事実を特定する手順と判断の基準を置く。
委譲先は別プロセスのCLIとして動くため、委譲元が内部状態を知る手段は記録と診断に限られる。

## 切り分けの順序

1. 原因分析の基準をそろえるため、`agent-basics:bugfix`を起動し、「観測と推測の区別」「場面ごとの確かめ方」を適用する。
2. 発生箇所を特定するため、[記録の所在](#記録の所在)から診断を取得する。
   通常の応答では`seconds_since_activity`で最後の活動からの経過を見て、絶対時刻や実行パラメーターの比較には`show(verbose=True)`を使う。
   API失敗の公開診断にはエラー種別・HTTPステータス・経過時間が、初期化診断には受信メッセージの種別と失敗箇所がある。
   Claudeの接続候補は`claude_connection_attempt`・`claude_connection_selected`・`claude_connection_failed`で確かめる。
   API切替は`claude_api_switch`、MCP再接続の成否は`claude_mcp_recovered`・`claude_mcp_recovery_failed`で確かめる。
   委譲先が初期化へ届かない時は、MCPのツールのプロセス（`mcp_worker.py`）での初期化の受信・取消・応答・未完了を`connection_id`と`request_id`の組で追跡する。
   Codexの開始・再開では、スキルを配信しないためのplugins設定とPostToolUse hookの設定も確かめる。
3. 停止の契機を特定するため、中断（`interrupted`）では`diagnostics.next_action`が示す行範囲を`sed -n '<開始行>,<終了行>p' -- <絶対パス>`で読み、受信シグナル、標準入力の切断、終了ステータスの有無を確かめる。
   親側が終了を始めた直接の理由は親側の記録にしか残らないため、`parent_connection_log.path`の親CLI接続ログと、終了イベント（`exited`・`signal_received`・`process_exited`）の時刻（`at`）を比べる。
   `parent_connection_log`が`path`でなく`reason`を返す起動では親の接続ログを特定できないので、別の方法で親側の記録を探す。
   保存場所の報告前にクラッシュした起動（依存解決の失敗や起動直後のエラー）は、終了診断も登録簿の`server_instance`も作らない。
   この時の手掛かりは、ランチャーが標準エラーへ出し親CLI接続ログに残る1行（診断ファイル未作成と推奨操作）だけである（終了コード0の`--check-dependencies`などでは出ない）。
4. 因果を裏付けるため、診断ログの`engine`・`launch_kind`と委譲先CLIの診断から、実際の起動パラメーターと成否を比べて発生箇所を特定・再現する。
   SDKや実行環境をそろえる再現は[外部プロセスでの再現](#外部プロセスでの再現)へ進む。

## 記録の所在

診断ログのディレクトリは`atk config get state_dir`の出力と一致する。
Claude Codeの作業ディレクトリのスラッグは、絶対パスの区切り文字や記号をハイフンへ置き換えた文字列である。

| 記録 | 所在 | 読み取れる事実 |
| --- | --- | --- |
| 担当のDB（IDが`a2-`で始まる担当） | `agents-runner/state.db`（SQLite）。`atk agents show <担当のID>`で読む | 担当の状態、依頼、結果、持ち主、会話のID |
| 担当のプロセスの起動のログ | `agents-runner/runner.log`と`agents-runner/steward.log` | 担当のプロセスか、それを始める常駐が起動できなかった理由 |
| 共通の診断ログ | 診断ログのディレクトリ直下の`agents-server.log`と、存在するバックアップ`agents-server.log.1`〜`.3` | 起動ごとの`engine`・`launch_kind`・`model_type`、初期化の成否とリトライ、状態遷移（`session_transition`）、開始・終了時の稼働数とホストの資源（`resource_snapshot`） |
| 起動単位の終了診断 | `agents-server-instances/<server_instance>.jsonl`。中断を返す`show`・`atk agents show`・`atk agents wait`の`error.diagnostics.path`や`interrupted_turns[].diagnostics.path`が同じファイルを指す | 起動時の`pid`・`cwd`・`parent_connection_log`、受信シグナル、標準入力の終端、停止で中断したturn、正常・例外終了、ランチャーが観測した終了コードと標準エラー末尾。`diagnostics.status`の`incomplete`はサーバーとランチャーの双方が記録を終えられずに終了したこと、`not_collected`は記録の開始前に中断したことを示す。転送側の要求単位の失敗と異常終了は名前に`-forwarder-`を含むファイル（`writer`は`forwarder`）にある |
| 共有serviceの起動診断 | `state_dir/services/agents-server/<generation>.stderr.log`と世代ごとのready JSON。受付世代は同じ領域の`generations.json`の`current`。Windowsでは昇格状態に応じて`agents-server-standard`（非昇格）か`agents-server-elevated`（昇格） | 新しい受付世代の起動の成否。診断supervisorがserviceの終了状態と標準エラー末尾（16KiB）を残す |
| 委譲先CLIの診断ログ | `delegate-debug/<UTC時刻>-<セッション識別子>-<launch_kind>.log`（初期化に失敗した起動はセッション識別子を含まない） | SessionStartフックの完了、MCPサーバーへの接続、機能フラグの取得、skillsの送信、`[engine] turn 1 start`への到達、セッション間メッセージの保留 |
| Claude CodeのMCPサーバー接続ログ | Claude CLIのキャッシュディレクトリ配下の`<スラッグ>/mcp-logs-<サーバー名>/<起動時刻>.jsonl`（Windowsは`%LOCALAPPDATA%\claude-cli-nodejs\Cache`） | MCPサーバーごとの接続完了の時刻と接続失敗 |
| 委譲先のトランスクリプト | `~/.claude/projects/<スラッグ>/<session識別子>.jsonl` | 委譲先が受けた指示と返した応答。初期化を終えなかった委譲先は作らないため、不在が初期化未到達の証拠になる |
| Antigravity・OpenCodeの公開イベントログ | 状態ディレクトリ配下の`agents-server/<ルートsession識別子>/logs/<session_id>.jsonl`（Antigravity）、`logs/opencode/<session_id>.jsonl`（OpenCode）。IDが`a2-`で始まる担当では`agents-runner/logs/`の下の、担当のIDでなく会話のIDの名前のファイル。`atk agents logs`で読む | 開始、本文、ツール呼び出し、トークン使用量、エラー。OpenCodeの`agent_toolkit_input`は渡した入力と要求モデルの記録で、実モデルの観測ではない。書き込み失敗はbackendの警告ログ、処理の最終状態はセッション状態で判断する |
| Claude CodeのMCP接続失敗 | 設定ディレクトリ直下の`mcp-needs-auth-cache.json` | プラグインのstdioサーバーへの接続失敗と時刻。新規起動・再開ごとに公開再接続APIを1回試し、回復しなかったものだけが`start`・`show`の警告になる |
| `atk agents wait`の案内済みの鍵 | `agents-server/<待ち行列のルートsession識別子>/wait-journal/journal.jsonl`。終了コード8の標準エラーが所在を示す | 委譲の木のrootで案内した行（`seq`・`keys`・`recipient`・`row`）。案内済みでもエージェントが読み終えたとは限らない。本文は末尾の行の`row`の`agent_message_path`が指すファイルから読む |
| セッション登録簿（古い版の管理サービスが動かした担当） | 状態ディレクトリの`agents-server/sessions/<session_id>.json`（会話の所有元、`server_instance`、`released_reason`）と、実行ホストの`~/.claude/sessions/<プロセス識別子>.json`（`sessionId`・`cwd`・`kind`・`entrypoint`） | 会話の所有元と起動単位、委譲先プロセスの登録 |
| 区間負荷 | サービス領域の`<generation>.load.json` | 稼働中の管理サービスのCPU・I/O・イベント数の約5分ごとの差分（直近9区間） |

## 診断ログの読み方

### 同期起動前の失敗

引き継ぎでない同期の`start`で呼び出し元を確定できなかったときは、`agents-server.log`で`stage=caller_scope tool=start`を探す。
`reason`は`ActionableError`なら`actionable_error`、それ以外は`unexpected_error`になる。
`connection_present`は接続IDの有無、`identity_keys`は渡された識別用の環境変数の名前（なければ`-`）、`identifier_present`は会話識別子を解決できたか、`native_codex`は要求の情報を優先した後でCodexと判定したかを示す。
識別処理自体が失敗したときは後の2つが`unconfirmed`になる。
この記録は識別値と例外の本文を残さないため、個別の会話や所有元は特定できない。
接続IDや変数があっても、最上位の呼び出し元であることは未確認（`trusted_top_level=unconfirmed`）である。

### Claudeの受信中のKeyError

`claude_session_failure`が`error=KeyError`なら、先に出た`claude_key_error_trace`に発生箇所のファイル名・関数名・行番号がある（会話ID、例外のキー、ソース行、ローカル変数は含まない）。
複数世代のログが同じファイルに並ぶため、行の順序だけでは対応する失敗を決められない。
発生行が参照する辞書を調べ、会話や入出力資源の登録だけでなく、イベントの種別などほかの参照先も確かめる。

### 会話の移譲と自動再開

- 「会話の移譲に失敗したため再試行を遅らせます」: 次の試行までの秒数が`delay`にある。
  想定外の例外では発生箇所も続く。
- 「失敗が続く会話の移譲を一時停止します」: 同じ移譲先で12回続けて失敗した。
  以後は15分間隔で試し、移譲先が変われば直ちに試す。
  以後の失敗は記録しないため、警告が止まっても移譲の成功を意味しない。
  成否は、登録簿の`server_instance`と`generations.json`の`current`が指す受付世代を比べて確かめる（一致すれば移譲済み、違えば別の世代がまだ所有している）。
  登録簿に`released_reason`があれば所有を手放し終えているので比べない。
  未送信と確かめた失敗は6回で止まり、文言が「未対応の会話状態の移譲」に変わる。
- 「閉じ終えた生I/Oの参照を外して移譲を続けます」: 所有の記録に従って会話を移すか手放す処理へ進んだ。
- `delegation_recovery_skipped ... reason=result_collected`: 所有元の停止で中断した会話の結果を委譲元が回収済みのため、自動再開を見送った。

### 利用上限の待機

利用上限の解除を待つ会話は、`api_error`の`limit_type`・`resets_at`と、従量課金での再開を次に確かめる時刻`payg_check_at`、接続別の失敗理由`connection_failures`・`payg_reason`を見る。
待つか、どこで続けるかの方針は`atk config usage --json`の`allocation.limits`で、対象の`engine`の`wait`・`continue_with`・`origin`を確かめる。
別の候補へ引き継いだ会話は、`error`の`configuredModelChanged`と`usageLimit`を持つ失敗で終わる。
待機の設計は[design-agents-server-runtime.md](design-agents-server-runtime.md)にある。

### 区間負荷の空出力

区間負荷を点検側が使うのは、`generations.json`の現行受付先と世代・起動識別子が一致し、終了から40分以内の区間だけである。
ファイルが未作成・旧形式・破損のときや起動の切替直後は、正常と判定しない。
空出力の理由は、同じサービス領域の現行世代を`generations.json`で確かめ、対応する`<generation>.load.json`の起動識別子と照合して調べる。
値を読む時は次の限定を守る。

- イベント数は受信したMCPメッセージ・内部RPCと資源のキューへ足したイベントの合計で、モデルの出力の数ではない。
- CPUはサービス自身のプロセス時間で、子プロセスを含まない。
- LinuxのI/Oは読み書きの回数とページキャッシュ経由を含む転送バイト数で、端末などや回収した子プロセスのI/Oも含みうる。
  WindowsのI/Oはファイル以外の転送を分離できない。
- 取得できない値は`null`（未計測）である。
  注意線は経過時間・担当数・イベント数に応じた目安で、公開の可否には使わない。

## 資源記録の読み方

- `resource_snapshot`は、記録時刻、ルートセッションID・セッションID、turn番号で各セッションの状態遷移ログと比べる。
- `running_total`・`running_by_root`は同じ状態ディレクトリで観測した実行中のセッション数で、待機中のプロセスや孫も数える。
  `running_by_root`には実行中が1件以上のルートだけが載る（0件なら空のオブジェクト）。
  自身が数に入るのはセッション開始時の記録だけで、稼働中のセッションへの追送は既存の開始記録の続きとして扱う。
- `counts_complete`が`false`なら集計が不完全で、確定値は`null`、読めた範囲の数が`observed_running_*`に入る。
  読めた範囲が0件でも全体の0件は確定しない。
  読取失敗の理由は`state_read_failures`にある。
- `load_average_1_5_15`・`available_memory_bytes`はホスト全体の値である（Windowsではロードアベレージを取らず理由を残す）。
  非アトミックに取った値なので、個々のセッションの影響や因果は同じ条件の比較で確かめる。
- `resource_snapshot_failed`は計測自体の失敗で、セッション本体の失敗と区別する。

## 共通ログの回転と保持

`agents-server.log`は8 MiBで回転し、バックアップを3世代残す（見込みの根拠は`_agents_server/logging_config.py`の`LOG_MAX_BYTES`）。
旧版の書き手が残る間はその小さいしきい値でも回転し、全書き手を更新した直後も旧版のしきい値で回った世代が残る。
事象を調べる時は、現行ファイルと存在するバックアップの行の時刻から、目的の時間帯が残っているかを先に確かめる。

## Windowsの境界試験とpytestの回収失敗の診断

委譲先の不具合ではなく、WindowsのCodex境界試験とpytestの回収失敗で採取した資源診断（`resource-diagnostics:`）を読む手順である。

- Codex境界試験では、試験開始・終了のpytest PIDとUTC時刻、App Serverの終了要求前・終了確認後の所有PID集合を対応付ける。
  各PIDの`created_at`と`ppid`で起動時刻と親子関係を確かめ、終了後の`unavailable: NoSuchProcess`を保持PID不在の照会結果と区別する。
- pytestの回収失敗では、標準エラーの`resource-diagnostics:`にある失敗パス・Windowsエラー番号・`before`・`after`を読む。
  `ownership.state`は`success`だけが保持PID照会の成功で、`unavailable`は採取不能、`unsupported`は対象外OSである。
  診断handleの自己PIDは外部の保持者と分けて記録され、同じPIDの別handleの有無は判別できない。
  CIの開始・終了行と試験開始の記録から、パッチまで含むPythonのバージョンと実行ファイル、runner image、Codex・pytest・xdistのバージョン、並列度、最終終了コードも比べる。
- 診断を採取できなかった場合も`next_action`に従い、元の回収例外のtracebackから失敗パス・winerrorを保存し、同じ実行の終了前後のPID記録・CI環境・最終コードを原因分析の担当へ渡す。

## 外部プロセスでの再現

1. 起動条件をそろえるため、`agent-toolkit/agent_toolkit/_agents_server/claude_options.py`の`_build_options`が作る`ClaudeAgentOptions`で`ClaudeSDKClient`を構成する。
   委譲先CLIは`--debug`でも標準エラーへログを出さないため、`ClaudeAgentOptions.extra_args`へ`--debug-file`と出力先の絶対パスを渡す。
2. 初期化へ到達させるため、`connect()`、`query()`、`receive_messages()`の順で必ず呼ぶ。
   `query()`を省くと初期化に到達しない。

## 調査で誤りやすい前提

- 共有serviceの更新では、新しい受付世代のreadyと受付先の切替、状態writerの切替、実turn終了後の制御移譲、raw資源の回収を別々に確かめる。
  `generations.json`と世代ごとのready JSON・stderr、登録簿と終了診断を対応付け、世代登録のPID起動世代、登録簿の制御所有者、raw資源のoriginを区別して照合する。
  stdio転送のEOFと会話を制御するserviceの終了は別の停止原因で、接続EOFだけで会話の終了と判断しない。
  健康な旧raw資源の提供者を`owner_lost`障害へ分類しない。
  移譲の成否が不明な時はqueryを再送せず、登録簿とbackendの物理記録で復旧する。
  初回の非協力型の旧stdioは自然終了まで旧接続を保ち、新しい通常のMCP起動から共有serviceを使う。
  資源と所有の分け方は[design-agents-server.md](design-agents-server.md)にある。
- 状態ファイルの`heartbeat_at`や、世代を集約した状態ファイル（`aggregate_projection: true`）の更新は、書き手が応答できることと表示が生きていることだけを示し、個々のturnの所有が生きている証拠ではない。
  会話の終了と所有は、登録簿に記録したプロセスの実在で判断する。
  所有サーバーの生存印のロックが保持されている間、いずれかのルートの状態ファイルを読めない間、失効していない直接の書き手を識別できない間は、所有の消失を確定しない。
- `start`の応答の`persistence_warnings`は永続化の失敗を示す。
  正常に開始したセッションなら同じ`session_id`で`show`・`send_message`・`atk agents wait`を続け、保存失敗の原因は診断ログで調べる。
  保存失敗だけを理由に新しい委譲先を起動しない。
- Claudeの委譲先が実際に動いた根拠は、診断ログの`engine`で確かめる。
  工程別のモデル設定でCodexが選ばれることがあるため、`start`時の`explore`の成功ログは別のbackendの動作を含みうる。
- プロセス起動が「委譲先の作業ディレクトリでプラグインの起動コマンドが失敗した」で拒否されたら、主な原因は委譲先の作業ディレクトリで`uv`や`uvx`を実行できないことである。
  例外情報の`cwd`と標準エラーを確かめ、miseの設定が未信頼なら隔離worktreeの準備手順に従って`mise trust`などを行う。
  準備手順は、dotfilesでは`.claude/skills/develop-dotfiles/references/worktree.md`「作業ツリーの準備」、他のリポジトリではそのリポジトリの開発スキルにある。
  それより前に起動した委譲先の接続エラーは、`mcp-needs-auth-cache.json`と接続ログから該当を探す。
- 起動直後の利用上限で次の候補へ切り替えた起動は、`excluded_candidates`に元の候補と`usageLimitExceeded`（Claudeは`429:<利用枠の種類>`）が載る。
  作業を始めたセッションは切り替えずに引き継ぎの失敗で返る。

## 担当を持つ管理サービスを止める

実行中のturnか自動再開待ちの担当を持つ管理サービスを止めるには、担当の終了を待つか、その担当を起動した会話からMCPの`kill`で中断してからSIGTERMを送る。

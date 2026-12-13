# agents_serverの委譲不具合の調査手順

`agents_server`が起動した委譲先が動作しない場合に、事実関係を特定するために確認すべき記録と手順をまとめる。
委譲先は別プロセスのCLIとして起動するため、委譲元が内部状態を知る手段は記録と診断に限られる。
そのため、観測手段は実装コードや実行環境の複数箇所に分散している。
共有状態ごとの保存場所と読み書きの担当モジュールは、`docs/development/internals-agents-server-state.md`を参照する。

## 観測できる記録の所在

診断ログが保存されるディレクトリは、`agent-toolkit/agent_toolkit/_common/state_paths.py`の`state_dir`によって解決され、`atk config get state_dir`の出力と一致する。
Linux環境では`platformdirs`の`user_state_dir("agent-toolkit", appauthor=False)`を使用し、相対パスの`XDG_STATE_HOME`は`HOME/.local/state`へ退避する。
Windows環境では`LOCALAPPDATA`配下の`agent-toolkit`を使用する。
`AGENT_TOOLKIT_STORAGE_ROOT`を指定した環境では、その配下の`state/agent-toolkit`を使用する。
Claude Codeの作業ディレクトリのスラッグは、絶対パスの区切り文字や記号をハイフンへ置換した文字列である。

`agents_server`の診断ログを出力する各モジュールは以下のとおり。

- MCPサーバーの起動・終了や初期化（initialize）の節目: `_agents_server/mcp_tools.py`および`mcp_transport.py`
  管理サービスでの初期化の受信、取り消し、応答、未完了の記録は、`connection_id`と`request_id`の組で追う。
  標準入力が終わると、転送側は管理サービスへ送った初期化要求や後続の要求に対する応答を最長10秒待つ。
  ローカルで応答済みなら管理側からの応答を受け取ってもホストに二重に返さない
- 起動単位ごとの終了診断: サーバー自身のイベントは`_agents_server/logging_config.py`（呼び出し元は`mcp_tools.py`・`mcp_transport.py`・`manager_registry.py`）。
  子プロセスの終了状態や標準エラー末尾のログは`scripts/launch.py`
- 候補ごとの初期化と候補の切り替え: `manager.py`。
  全バックエンドの探索（explore）には通常のコマンド実行を用いる。
  起動応答の`excluded_candidates`や警告ログから、CLIのインストール状況、認証、モデルの可用性に関する失敗原因を調べる。
  Codexの開始・再開時には、スキルを配信しないためのplugins設定と、PostToolUse hookの設定を確認する。
  専用サンドボックスのprobeは使用しない
- 起動後の保存失敗（agents_serverのセッション登録簿`<状態ディレクトリ>/agents-server/sessions/<session_id>.json`、待機対象、状態ファイルなど）: `manager.py`と`state.py`。
  予約保存やheartbeatの失敗は、書き込み主体の状態ファイルやセッション識別子の一覧とともに`status_file.py`および`manager_base.py`が記録する。
  いずれもスタックトレースを含み、置換元・置換先のパスは例外オブジェクトの`add_note`による注記に記載される。
  共通のアトミック置換処理（`_common/atomic_file.py`）では、Windows環境特有のWinError 5や32に対して1秒未満の有限回数でリトライし、上限到達後や対象外のエラーでは既存の内容を保ったままエラーを返す
- セッションの状態遷移（`session_transition`）: `manager.py`・`manager_registry.py`・`manager_resume.py`・`state.py`
- 開始時および終了時のリソース記録（`resource_snapshot`）: `resource_snapshot.py`
- AntigravityおよびOpenCodeの子プロセス管理・イベント保存・終了処理: `cli_turn.py`。
  通信フォーマット（wire形式）の解釈は`antigravity.py`と`opencode.py`が担当する。
  OpenCodeの起動には`opencode run --format json --auto --model <provider/model> --variant <effort>`を用い、セッション継続時には`--session`を渡す。
  起動候補として指定したモデルと、イベントログから実際に観測されたモデル識別子は区別して扱う

| 記録 | 所在 | 読み取れる事実 |
| --- | --- | --- |
| `agents_server`の診断ログ | 診断ログのディレクトリ直下の`agents-server.log`と、存在するバックアップ（`agents-server.log.1`〜`agents-server.log.3`） | 起動ごとの`engine`、`launch_kind`、`model_type`、初期化の成否とリトライ、セッションの状態遷移、開始・終了時の稼働数とホストリソース |
| 起動単位の終了診断 | 診断ログのディレクトリ直下の`agents-server-instances/<server_instance>.jsonl`。中断エラーを返す`show`・`atk agents show`・`atk agents wait`の`error.diagnostics.path`や`interrupted_turns[].diagnostics.path`が同じファイルを指す。参照元のセッション登録簿と終了結果が残っている間は保持される | 起動時の`pid`・`cwd`・親CLIの接続ログ候補（`parent_connection_log`）、所属ルートと書き込み主体、受信シグナル、標準入力の終端、プロセス停止により中断したセッションとターン、正常・例外終了の別、ランチャーが観測した終了コード・シグナル・標準エラー末尾。`diagnostics.status`の`incomplete`はサーバーとランチャーの双方が記録を完了できずに終了したことを示し、`not_collected`は記録を開始する前に中断したことを示す。所在を報告する前にクラッシュした起動ではこのファイルが作成されず、ランチャーが親CLIの接続ログに残す標準エラー1行のみが手がかりとなる。`parent_connection_log`が理由コード（`unsupported_parent`または`not_found`）を返す起動では親の接続ログを特定できない。転送側の要求単位の失敗と異常終了は、名前に`-forwarder-`を含むファイル（`writer`は`forwarder`）に残る |
| 委譲先CLIの診断ログ | 診断ログのディレクトリ直下の`delegate-debug`配下。名前はUTC時刻、セッション識別子、`launch_kind`をハイフンで連ねた`.log`（セッション識別子は初期化完了時に付与されるため、初期化に失敗した起動では含まれない）。世代保持の上限を超えたログは次回の起動時に自動削除される | SessionStartフックの完了、MCPサーバーへの接続、機能フラグの取得、skillsの送信、`[engine] turn 1 start`への到達、セッション間メッセージの保留状態 |
| Claude Codeが委譲先ごとに残すMCPサーバー接続ログ | Claude CLIのキャッシュディレクトリ配下の`<作業ディレクトリのスラッグ>/mcp-logs-<サーバー名>/<起動時刻>.jsonl`（Windows環境のキャッシュパスは`%LOCALAPPDATA%\claude-cli-nodejs\Cache`） | 各MCPサーバーへの接続完了時刻と接続失敗の記録 |
| 委譲先セッションのトランスクリプト | `~/.claude/projects/<作業ディレクトリのスラッグ>/<session識別子>.jsonl` | 委譲先が受信した指示と返した応答内容。初期化を完了しなかった委譲先はこのファイルを作成しないため、ファイルが存在しないこと自体が初期化未到達の証拠となる |
| Antigravity・OpenCodeの公開イベントログ | 状態ディレクトリ配下の`agents-server/<ルートsession識別子>/logs/<session_id>.jsonl`（Antigravity用）および`logs/opencode/<session_id>.jsonl`（OpenCode用） | 開始、メッセージ本文、ツール呼び出し、トークン使用量、エラー発生などのイベント。OpenCodeの`agent_toolkit_input`は渡した入力と要求モデルの補助記録であり、実モデルの観測を保証するものではない。閲覧には`atk agents logs`を使用する |
| Claude CodeのMCP接続失敗の記録 | 設定ディレクトリ直下の`mcp-needs-auth-cache.json` | プラグインのstdioサーバーへの接続失敗履歴と発生時刻。プロセスの新規起動や再開ごとに公開再接続APIを1回試行し、回復しなかった失敗のみがstart/showの警告として記録される |
| `atk agents wait`の案内済みの鍵の記録 | 状態ディレクトリ配下の`agents-server/<待ち行列のルートsession識別子>/wait-journal/journal.jsonl`。終了コード8の標準エラーが所在を示す | 委譲の木のrootで案内した行（1行1件の`seq`・`keys`・`recipient`・`row`。`row`は本文と通知の内容を持たない。上限を超えると古い鍵を先頭行へ畳む）。案内済みであってもエージェントが読み終えたとは限らない。末尾の行の`row`の`agent_message_path`が指す本文ファイルからメッセージ本文を読む |
| 実行ホスト上のセッション登録簿 | `~/.claude/sessions/<プロセス識別子>.json` | `sessionId`、`cwd`、`kind`、`entrypoint`、メッセージ送受信用の識別名（委譲先プロセスも登録される） |

## 切り分けの順序

1. 原因分析の基準を揃えるため、`agent-basics:bugfix`を起動し、`agent-basics:bugfix/SKILL.md`「観測と推測の区別」「場面ごとの確かめ方」を適用する。
2. 発生箇所を特定するため、「観測できる記録の所在」から診断を取得する。
   通常の応答では`seconds_since_activity`で最後の活動からの経過時間を確認し、絶対時刻や実行パラメーターの比較には`show(verbose=True)`を使う。
   API失敗の公開診断にはエラー種別、HTTPステータスコード、経過時間、初期化診断には受信メッセージの種別と失敗箇所の詳細がある。
   Claude接続候補の試行・選択・失敗は`claude_connection_attempt`・`claude_connection_selected`・`claude_connection_failed`を確認する。
   API切替は`claude_api_switch`、MCP再接続成否は`claude_mcp_recovered`・`claude_mcp_recovery_failed`を確認する。

3. 停止契機を特定するため、中断（`interrupted`）では`diagnostics.next_action`の行範囲（`sed -n '<開始行>,<終了行>p' -- <絶対パス>`）で終了診断を読む。
   受信シグナル、標準入力の切断、終了ステータスの有無を確認する。
   親側が終了を開始した直接の理由は親側の記録にのみ残るため、`parent_connection_log.path`の親CLI接続ログと終了イベント（`exited`・`signal_received`・`process_exited`）の時刻（`at`）を突き合わせる。

   `parent_connection_log`が`path`でなく`reason`を返す場合は、親接続ログの所在を特定できないため別の方法で親側の記録を確認する。
   `unsupported_parent`は`CLAUDECODE`が`1`以外（親がClaude Code以外）、`not_found`はClaude CLIのキャッシュを解決できないか、該当スラッグ配下に起動時刻以前の`mcp-logs-*agents*server*`ログがないことを示す。

   保存場所の報告前にクラッシュした場合（依存解決失敗や起動直後のエラーなど）は、診断ファイルも登録簿の`server_instance`も作られない。
   ランチャーが標準エラーへ出す1行（診断ファイル未作成と推奨操作を含む）が親CLI接続ログに残る唯一の手掛かりとなる。
   終了コード0の正常終了（`--check-dependencies`など）ではこの行は出ない。

4. 因果を裏付けるため、診断ログの`engine`・`launch_kind`と委譲先CLIの診断を使い、実際の起動パラメーターと成否を比較して発生箇所を特定・再現する。
   SDKや実行環境を統一する再現は「外部プロセスでの再現」へ進む。

## 資源記録の読み方

- リソーススナップショット（`resource_snapshot`）は、記録時刻、ルートセッションID・セッションID、ターン番号をもとに、各セッションの状態遷移ログと突き合わせて確認する。
- `running_total`および`running_by_root`は、同一の状態ディレクトリ内で観測された実行中（running）のセッション数を示し、待機中プロセスや孫セッションもカウントに含まれる。
  現行版の`running_by_root`には実行中のセッションが1件以上あるルートだけが載り、実行中が0件なら空のオブジェクトになる。
  旧版が書いた行には値が0のルートも載るため、全体の件数は写像の有無ではなく`counts_complete`と`running_total`で判断する。
  自身が含まれるのはセッション開始時のスナップショットだけである。
  稼働中のセッションへの追加入力（追送）は、既存の開始記録の続きとして扱われる。
- `counts_complete`が`false`の場合は集計が不完全であることを示し、確定値は`null`となって読み取れた範囲の数値が`observed_running_*`に格納される。
  現行版の`observed_running_by_root`にも、実行中のセッションを1件以上観測したルートだけが載る。
  読み取れた範囲が0件でも全体の0件は確定せず、読み取りの失敗理由は`state_read_failures`に残る。
- `load_average_1_5_15`および`available_memory_bytes`はホストマシン全体のリソース値である（Windows環境ではロードアベレージは未取得となり、その旨の理由が残される）。
  リソース値の欠落理由を示す`unavailable_fields`は件数の集計とは独立しており、`counts_complete`が`true`の行にも残りうる。
  これらは非アトミックに取得された値であるため、個々のセッションが与えた影響や因果関係の特定には同一条件下での比較を要する。
- `resource_snapshot_failed`はリソース計測処理そのものが失敗したことを示すイベントであり、セッション本体の処理失敗とは区別して扱う。

## 共通ログの回転と保持の見込み

`agents-server.log`は8 MiBを目安に回転し、バックアップを3世代残す（現行ファイルを含めて約32 MiB）。
各書き手は回転と追記を同じファイルロックで保護し、ロックを手放す前にログ本体を閉じる。
旧版の書き手が混在する間は、その書き手の小さいしきい値でも回転する。
全書き手を更新した直後も、旧版のしきい値で回った世代は残る。
事象を調べる時は、現行ファイルと存在するバックアップの行時刻から、目的の時間帯を確かめる。

2026年12月11日のeuryaleの共通ログ4ファイル（約26分）から、実行中0件のルートを除いた場合の出力量を試算すると、平均約315 kB/時、完全な5分区間の最大を時間換算して約594 kB/時だった。
その区間の記録頻度をもとに、ルート1,230件・資源記録216件・その他2,484行の合成入力を1時間分として同じロガーに書かせた。
出力量は変更前の12,048,006バイトから変更後の628,776バイトに減った。
現行ファイルを数えず、各バックアップの回転時の空きに観測範囲の最大レコード（10,953バイト）を見込むと、有効な容量は`3 × (8 MiB − 10,953バイト)`になる。
8 MiBのしきい値で回ったバックアップが3世代揃った状態では、これを大きい方の率（628,776バイト/時）で割ると、約40時間の保持が見込める。
これはこの出力量での見込みであり、実環境での連続24時間の確認や、負荷・レコード長が異なる場合の最低保持時間の保証ではない。

## 外部プロセスでの再現

1. 起動条件を揃えるため、`agent-toolkit/agent_toolkit/_agents_server/claude_options.py`の`_build_options`が生成する`ClaudeAgentOptions`で`ClaudeSDKClient`を構成する。
   診断ログの採取には`ClaudeAgentOptions.extra_args`へ`--debug-file`と出力先の絶対パスを指定する。
2. 初期化へ到達させるため、`connect()`、`query()`、`receive_messages()`の順で必ず呼び出す。
   `query()`を省くと初期化に到達しない。

## 調査で誤りやすい前提

- 共有serviceの更新では、新しい受付世代のreadyと受付先の切替、状態writerの切替、実turn終了後の制御移譲、raw資源の回収を別々に確認する。
  管理サービスの名前空間にある`generations.json`と世代ごとのready JSON・stderr、既存登録簿と終了診断を対応付ける。
  接続EOFだけで会話終了と判断せず、健康な旧raw資源の提供者を`owner_lost`障害へ分類しない。
  移譲の成否不明ではqueryを再送せず、既存登録簿とbackendの物理記録で復旧する。
  初回の非協力型旧stdioは自然終了まで旧接続を保持し、新しい通常MCP起動から共有serviceを使う。
  資源の定義と移譲は[管理サービス設計の「受付・状態writer・実行資源の移譲」](design-agents-server-service.md#受付状態writer実行資源の移譲)を参照する。
- `start`ツールの応答に含まれる`persistence_warnings`は、セッション情報の永続化に失敗したことを示している。
  セッション開始の成否は`status`および`excluded_candidates`も併せて確認し、すべての候補が除外されていた場合は返されたセッションを利用不能と判断する。
  正常に開始できたセッションであれば、同じ`session_id`を用いて`show`、`send_message`、`atk agents wait`を継続して実行し、保存失敗の原因は診断ログ側で確認する。
  保存失敗だけを理由に新しい委譲先を起動せず、同一セッションで処理を継続する。
- Claudeの委譲先が実際に動作しているかの根拠は、診断ログ内の`engine`で確認する。
  工程別のモデル設定によってCodexが選ばれる場合があるため、`start`実行時の`explore`（事前探索）の成功ログは別のバックエンドの動作可能性を含む。
- 委譲先CLIは、`--debug`オプションを指定しても標準エラー出力にはログを出力しない。
  詳細な診断情報を採取するには、必ず`--debug-file`オプションを使用してファイルに出力させる。
- プロセス起動が「委譲先の作業ディレクトリでプラグインの起動コマンドが失敗した」というエラーで拒否された場合、主な原因は委譲先の作業ディレクトリで`uv`や`uvx`を実行できないことである。
  例外情報に記録された`cwd`や標準エラー出力を確認する。
  miseの設定が未信頼（untrusted）になっている場合は、隔離worktreeの環境を準備する手順（`agent-toolkit/skills/implement/SKILL.md`の手順3と対象リポジトリの開発スキル）に従って`mise trust`を実行するなどの準備をする。
  それ以前に起動した委譲先の接続エラーは、前述の接続失敗記録の一覧から該当ログを確認する。

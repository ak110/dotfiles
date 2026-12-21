# agents_serverの共有状態と読み書きの担当：診断とログ

## 診断とログ

共有serviceの起動診断は`state_dir/services/agents-server/<generation>.stderr.log`と世代ごとのready JSONで確認する。
Windowsでは、実行時の昇格状態に応じて`agents-server-standard`または`agents-server-elevated`の診断を読む。
終了診断は下表の既存インスタンス記録を使い、診断supervisorがserviceの終了状態と16KiBの標準エラー末尾を保持する。
stdio転送のEOFと、会話を制御するserviceの終了は別々の停止原因として扱う。
世代登録のPID起動世代、既存登録簿の制御所有者、raw資源のoriginを区別して照合する。
認証値はこれらの記録の保存対象から除外する。
資源と所有者の関係は[管理サービス設計の「受付・状態writer・実行資源の移譲」](design-agents-server-service.md#受付状態writer実行資源の移譲)を参照する。

| 共有状態 | 基準となる保持先 | 読む主体 | 更新できる主体 |
| --- | --- | --- | --- |
| Codexコンパクションの計測記録 | `<状態ディレクトリ>/compaction/<thread_id>.jsonl` | `atk run-script session-review-evidence` | `agents_server`のCodexバックエンド |
| MCPサーバーの起動単位の終了診断（開始、Managerの所属ルート、受信シグナル、stdio切断、停止で中断したturn、正常・例外終了、起動ランチャーが観測した終了状態と標準エラー末尾） | `<診断ログのディレクトリ>/agents-server-instances/<server_instance>.jsonl`（追記専用のJSON Lines形式。1ファイルあたり最大64KiB） | 中断を返すMCPツールの`show`、`atk agents show`、`atk agents wait`（表示時点で`diagnostics.status`を評価する）、MCPサーバー起動時およびSessionEnd時のクリーンアップ処理、終了の経緯を調査する処理 | 該当インスタンスのMCPサーバー（`_agents_server/logging_config.py`）、およびそのサーバーを子プロセスとして起動して終了を監視する`scripts/launch.py`（`process_exited`イベントのみ）。ランチャーは環境変数`AGENT_TOOLKIT_AGENTS_SERVER_LAUNCH_RECORD`で指定された一時ファイルを介してサーバーから出力先パスを受け取る。MCPホストが会話ごとに起動する転送側（`_agents_server/service_forward_link.py`の`ForwardDiagnostics`、`writer`は`forwarder`）は要求単位の失敗と異常終了を最初の失敗のときに`-forwarder-`を含む名前のファイルへ書き、所在を標準エラーへ出す |
| 委譲先CLI自身の診断ログ | `<診断ログのディレクトリ>/delegate-debug/<起動時刻>-<session識別子>-<起動区分>.log` | 初期化失敗などのトラブルを事後調査する処理 | Claudeバックエンド（ファイルの作成、初期化完了後のリネーム、保持世代数を超えた古いログの削除を担当） |
| Antigravityの公開イベントログ | `<状態ディレクトリ>/<ルートsession識別子>/logs/<session_id>.jsonl` | `atk agents logs`、`atk run-script session-review-evidence`、セッションのイベント推移を調査する処理 | Antigravityバックエンド。入力とACPの`session/update`・turnの応答を追記する。移行前の記録は従来の形式で読む |
| OpenCodeの公開イベントログ | `<状態ディレクトリ>/<ルートsession識別子>/logs/opencode/<session_id>.jsonl` | `atk agents logs`、`atk run-script session-review-evidence`、推定利用料金の集計処理 | OpenCodeバックエンドおよび共通モジュールの`cli_turn.py`。公開JSONイベントとともに、入力内容や要求モデルを示す`agent_toolkit_input`を追記する。要求モデルの情報は、実際の観測モデル名とは区別して記録する |

| 対象 | モジュール |
| --- | --- |
| 開始・終了時の稼働数やホストリソースの診断記録 | `resource_snapshot.py` |

### 同期起動前の失敗

引き継ぎではない同期の `start` で呼び出し元を確定できなかったときは、状態ディレクトリの `agents-server.log` で `stage=caller_scope tool=start` を探す。
`reason` は `ActionableError` なら `actionable_error`、それ以外は `unexpected_error` になる。
`connection_present` は接続IDの有無、`identity_keys` は呼び出し元の識別に関わる環境変数のうち渡された名前（なければ `-`）を示す。
`identifier_present` は会話識別子を解決できたか、`native_codex` は要求の情報を優先した後でCodexと判定したかを示す。
識別処理自体が失敗したときは両方とも `unconfirmed` になる。
この記録から個別の会話や所有元は特定できない。
このログには識別値や例外の本文を残さない。
接続IDや変数があっても、最上位の呼び出し元であることは未確認（`trusted_top_level=unconfirmed`）である。

### Claudeの受信中のKeyError

`agents-server.log` の `claude_session_failure` で `error=KeyError` の場合、先に出力した `claude_key_error_trace` に発生経路のファイル名・関数名・行番号が残る。
この経路には会話ID、例外のキー、ソース行、ローカル変数を含めない。
複数世代のログが混在するため、行の順序だけではどの失敗に対応するかを断定できない。
発生行で参照している辞書を調べ、会話や入出力資源の登録だけでなく、イベントの種別などほかの参照先も確かめる。

### 会話の移譲と自動再開の記録

`agents-server.log`には、移譲の失敗と再開の見送りが次の形で残る。

- 「会話の移譲に失敗したため再試行を遅らせます」: 次の試行までの秒数が`delay`に入る。
  `KeyError`のような想定外の例外では発生経路も続く。
- 「失敗が続く会話の移譲を一時停止します」: 同じ移譲先で12回続けて失敗した。
  以後は15分間隔で試し、移譲先が変われば直ちに試す。
  この後の失敗は記録しないため、警告が止まっても移譲の成功を意味しない。
  成否は2つの`server_instance`を比べて確かめる。
  会話の所有元は登録簿`state_dir/agents-server/sessions/<session_id>.json`にある。
  受付世代は`state_dir/services/agents-server/generations.json`の`current`が指す項目にある。
  Windowsの受付世代は、`agents-server`の代わりに`agents-server-standard`（非昇格）か`agents-server-elevated`（昇格）の下にある。
  登録簿に`released_reason`があれば所有を手放し終えているため、比べない。
  一致すれば移譲済みで、違えばまだ別の世代が所有している。
  未送信と確かめた失敗は6回で止め、文言が「未対応の会話状態の移譲」に変わる。
- 「閉じ終えた生I/Oの参照を外して移譲を続けます」: 所有の記録に従って会話を移すか手放す処理へ進んだ。
- `delegation_recovery_skipped ... reason=result_collected`: 所有元の停止で中断した会話の結果を委譲元が回収済みのため、自動再開を見送った。

### 稼働中の管理サービスの区間負荷

サービスの既存監視周期で、同じ起動のCPU・I/Oの累積値から約5分ごとの差分を求める。
世代とPIDの起動識別子、区間の開始・終了、単調時計で測った経過秒、巡回時に観測した稼働担当数の最大値、イベント数を残す。
イベント数は受信したMCPメッセージ・内部RPCと、サービスが資源のキューに追加したイベントの合計であり、モデルの出力を数えた値ではない。
サービスの監視が15秒を超えて途切れた時や時計が逆行したときは基準を取り直す。

CPUはサービス自身のプロセス時間（秒）であり、子プロセスのCPUは含まない。
LinuxのI/Oは読み書き操作の回数とページキャッシュ経由を含む転送バイト数で、端末などや回収した子プロセスのI/Oも含みうる。
WindowsのI/Oはプロセスの読み書き転送の回数とバイト数で、ファイル以外の転送を分離できない。
取得できない値は `null`（未計測）にする。

各世代のサービスが、そのサービス領域の `<generation>.load.json` に直近9区間までを原子的に保存する。
点検側は既存の `generations.json` の現行受付先と世代・起動識別子が一致し、終了から40分以内の区間を使う。
ファイルが未作成・旧形式・破損している場合や、起動が切り替わった直後は正常とは判定しない。
空出力の理由を調べるときは、同じサービス領域の現行世代を `generations.json` で確かめ、対応する `<generation>.load.json` と起動識別子を照合する。
セッション状態の確保記録は、通知の表示を証明しない。
注意線は経過時間、担当数、イベント数に応じて設定し、公開の可否には使わない。

診断ログの出力先ディレクトリは`agents-server.log`が配置される階層とし、`agent-toolkit/agent_toolkit/_agents_server/logging_config.py`の`state_dir`がこれを解決する。
AntigravityやOpenCodeのイベント処理を調査する際は、前述の表に記載された公開イベントログを確認する。
書き込み失敗が発生している場合はバックエンドの警告ログを参照し、イベント処理の最終状態はセッション状態から判断する。

リソース記録の処理は、セッションの開始時および終了時に同一状態ディレクトリ内のすべてのルートを走査し、一覧表示と同様の基準で重複セッションや失効した状態ファイルを除外する。
自プロセスが所有するセッションは、最新のメモリー状態を優先して上書きする。
記録は既存の`agents-server.log`に保存される。
なお、このリソース集計は非アトミックな観測処理であるため、読み取りに失敗した場合はデータの完全性欠損として記録する。
ロードアベレージや利用可能メモリー量はホスト全体の値であり、セッション個別のリソース消費量とは明確に区別して扱う。

`docs/development/internals-agents-server-state.md`「判定を確定する前に確認すること」の共有領域の掃引後に、次のログ回収を行う。

続いて、インスタンスごとの終了診断ログを回収する。
参照元となるのは、掃引処理後に残っている登録簿内の`server_instance`・`interrupted_turns`、および各ルートの終了結果ファイル内の`error.diagnostics.server_instance`である。
これらの参照元が存在しない7日以上経過したログファイルを削除する。
なお、ログディレクトリ全体の合計サイズが64MiBを超える場合は、参照元が存在しないログファイルを対象に、更新日時が古いものから順に7日未満であっても前倒しで削除する。
有効な参照元が存在するログファイルや、現在稼働しているサーバー自身のインスタンスログは削除しない。

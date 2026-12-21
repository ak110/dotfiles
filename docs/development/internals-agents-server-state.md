# agents_serverの共有状態と読み書きの担当

## 共通事項

`agents_server`の状態は、以下の4つの形式で保持・表現される。

1. 共有管理サービスの会話別メモリー
2. 状態ディレクトリ内のファイル
3. フックが記録するセッション状態
4. statuslineが参照する射影データ

コンポーネント（実行主体）ごとに更新できる範囲が異なる。
挙動を確認する際は、関係するすべての処理フローを網羅して確認する（単一の処理だけを追跡すると、別の処理がその状態を更新していることを見落としやすくなる）。

状態ディレクトリは、`atk config get state_dir`が返すディレクトリ配下の`agents-server`を使用する。
配置とセッション識別子の検証は`agent-toolkit/agent_toolkit/_agents_server/shared_layout.py`が担当する。

process-loop、レーン操作、配布物保持が共有する状態も、同じ`state_dir`の下に保持する。
具体的な保持先は「共有状態資料の選択」から該当する資料を読む。

## 実行主体

| 実行主体 | 実体 | 寿命 |
| --- | --- | --- |
| MCP転送 | `agents_server_mcp.py`から`_agents_server/service_forward.py`を起動する。接続内のstdioと認証済みローカルIPCの中継は`_agents_server/service_forward_link.py`が行う | 接続単位。Manager・backend・MCP SDKを読み込まず、接続EOFで会話を閉じない |
| MCP起動時の発見 | `_agents_server/mcp_discovery.py`。管理サービスの準備中に同じ配布物のMCP初期化とツール定義を返す | 接続準備中だけ。Manager・backendを読み込まず、配布物の保持先を解決したりリースを登録したりしない |
| 共有管理サービス | `_agents_server/service.py`。公開6操作は既存の`mcp_tools.py`、会話別Managerは`service_context.py`、世代移譲は`service_coordinator.py`、受付の公開は`service_acceptance.py`、移譲の送り出しは`service_session_move.py`、取り込みは`service_adoption.py`が担当する | 同じOSアカウント・状態領域で共有する。会話ごとに環境・cwd・親settings、Manager・root・待機を分ける。effort・release・heartbeatを中央で巡回し、実ホスト死亡はPID起動世代で確認する |
| `atk`のCLI | `atk agents wait`、`atk agents notify`、`atk agents list`、`atk agents show`、`atk agents logs`、`atk lane create/integrate/delete`など | コマンド呼び出しごとに起動する短命なプロセス。現在のセッション識別子を取得して動作する。レーン操作では既存のセッション登録情報の参照のみを行う |
| フック | `agent-toolkit/agent_toolkit/_hooks/posttooluse.py`。観測記録の読み書きは`_hooks/agents_server_observations.py`が担当する | ツール実行イベントごとに起動する短命なプロセス。入力JSONから現在のセッション識別子を取得する |
| statusline | `rust/claude-statusline` | 描画更新ごとに起動する短命なプロセス。入力JSONから現在のセッション識別子を取得する |

MCP転送の接続方式（ホストが`server/discover`で始める新方式と、`initialize`で始める旧方式）は次の仕様に従う。

- 管理サービスとの接続準備（`Forwarder.attach`）が終わるまで、`Forwarder.startup_messages`はリストである。
  この間に届いたidを持つ`server/discover`は管理サービスへ送らず、転送側が`-32601`を返してホストを旧方式へ退避させる。
  続く`initialize`と`tools/list`には`mcp_discovery.py`が先に応答するか、準備を終えた管理サービスが応答する。
- 転送側は`ensure_service`より先に入力の読み取りを始める。
  この順序のため、管理サービスが稼働済みでも、ホストが起動直後に送る最初の`server/discover`は通常は準備中に届く。
  2026-12-07にClaude Code 2.1.337の通常起動を受動的に記録した6回は、すべて旧方式で始まった。
- 準備中の`server/discover`を本体の準備完了まで保留しない理由は、管理サービスの起動待ちがホストの待機期限を超えると、ホストが旧方式で初期化した後に新方式の応答が届くためである。
  届いた後は、同じ接続の`tools/list`と`tools/call`が`-32602`で失敗する（20261130-173301-001と同じ型）。
  同じ日の対照では、保留する版で管理サービスを新規に起動したとき、ホストは約3秒で`server/discover`の待機を打ち切って旧方式へ移り、上記の失敗が起きた。
  管理サービスが稼働済みの条件では、起動から初回のツール取得までの時間に方式による差はなかった（旧方式0.56〜0.74秒、新方式0.60〜0.73秒、各2回）。
  退避で増えるのは、`-32601`の応答から`initialize`の送出までの1往復（数ミリ秒）だけである。
- 旧方式の接続は、世代交代で転送側が成功済みの`initialize`を新しい世代へ送り直し、`notifications/tools/list_changed`を通知する。
  ホストは再接続せずに操作を続けられる。
- 準備完了後に届いた`server/discover`は管理サービスへ転送する。
  新方式で確立した接続は世代交代後も新方式を保ち、拒否された`initialize`を送り直さない。
- 準備中の`server/discover`へ新方式で応答する変更や、準備中に保留する変更は、次の2点を示してから行う。
  1つ目は、準備に時間がかかる起動でホストが旧方式へ退避した後に新方式の応答が届かないこと。
  2つ目は、`server/discover`を送らない従来ホストでも初期化とツール取得が保たれること。
  現行の分岐は`service_forward_test.py`の`test_discover_during_startup_is_rejected_locally_to_keep_the_legacy_era`が固定する。

環境変数`CLAUDE_CODE_SESSION_ID`には子プロセスの起動時に現在のセッション識別子が設定される。
共有サービスは接続から受け取った`CallerContext`とリクエストの会話IDを使い、サービス自身の起動環境を会話の推定元から除外する。
同一プロセス内で会話が切り替わり、リクエストに新しい会話IDがない場合は、起動時の環境に基づく会話の識別に限られる。
`start`が付与する委譲元の記録情報（`kind="launcher-record"`。`ManagerBase.launcher_record_context`が生成）も、元発話との一致を確認する。
データを利用する側は、明示された出所情報や取得済みの`record`・`line`を優先し、対象の発話と一致しているか確認する必要がある。
`session-review-evidence`の`--delegation-record parent`および`--delegation-record root`は、委譲先自身を起点として直接の委譲元や最上位の会話を解決する。
親子関係の判定ロジックは`_common/session_parents.py`に共通化されており、ログ等の記録に残っている起動結果を、登録簿作成時の委譲元情報よりも優先して扱う。
実ホストのPID世代と親settingsは、`service.py`がOS認証した転送側peerの祖先から確認し、確認不能なら会話を保持する。

`_meta.threadId`を持つリクエストは、`mcp_tools.py`のリクエスト単位のContextVarが該当会話のManagerを選ぶ。
同じ会話IDへの接続はサービス内のManagerへ合流し、会話ごとのrootとwriterを保持する。
最初のリクエストに応答する前に子の復旧起動と状態の公開を終え、既存aliasesの形式でCLIへの対応を保存する。
同じ会話の初期化だけを排他し、異なる会話の接続は並行して初期化できる。
会話IDのないリクエストは接続固有の識別子と起動環境からrootを解決し、別の匿名接続と混同しない。

## 管理サービスの世代登録

管理領域は`state_dir/services/agents-server`とし、既存セッション・結果領域の`state_dir/agents-server`と区別する。
Windowsの管理領域は、通常権限では`services/agents-server-standard`、昇格時は`services/agents-server-elevated`に分ける。
公開済みの配布物（`published-distributions.json`）と内容が一致しない配布物から接続する呼出元は、配布物別の隔離領域（`agents-server-isolated-<sha256>`）を使う。
内容の一致は配布元のパスによらず判定し、同じ内容を別の場所に置いた配布物（開発用のmarketplaceなど）も通常の管理領域を使う。
呼出元は環境変数`AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE`で領域を指定でき、指定は判定より優先する。
値`normal`は通常の管理領域を明示し、`distribution:<配布元>`はその配布元の隔離領域を指す。
`AGENT_TOOLKIT_STORAGE_ROOT`で保存先を隔離した`distribution:<配布元>`領域では、配布元の異なる別の配布物が接続しても自分の世代を予約・公開せず、稼働中の受付先へつなぐか領域の配布元から起動する（配布元が不在なら代替せず失敗する）。
検証対象の配布物だけを動かす隔離では領域の名前を指定せず、任意の名前を指定した場合は同じ名前を渡した他の配布物とも管理サービスを共有する。
process-loopのスーパーバイザーは、会話の状態を持つ領域を最初の起動で記録し、コードの位置が変わった後もこの変数で同じ領域を子へ渡す。
変更前の判定規則を持つ呼出元が隔離として渡した領域は、受け取った管理サービスが自分の規則でも判定し直し、どちらかが自分の管理領域と一致すれば受け付ける。
`service_generations.py`が`generations.json`へ受付先、コード実体・バージョン、準備順、OSプロセス世代を保存する。
これはジョブ管理表ではなく、実行の復旧には既存セッション登録簿とbackendの物理記録を使う。
`startup.lock`・`publish.lock`・`generations.lock`は固定名で保持し、世代ごとの`<generation>.json`にreadyの接続先、`<generation>.stderr.log`に起動診断を置く。
転送側は世代の識別（`service_forward.code_identity`）の結果を`code-identity/index.json`へ保存し、rootの全モジュールの識別（inode・更新時刻・大きさ）が同じ間はその結果を使う。
接続切替時に公開済みの受付先が生存していれば、起動候補を計算せず、登録された接続先とプロセス識別を使って再接続する。
直下の`*.json`は世代の記録だけに使うため、この索引は下位のディレクトリへ置き、壊れた索引は再計算した結果で置き換える。
認証値はIPCの非永続context内だけで扱い、世代登録・ログ・再開情報へ保存しない。
Linuxは相互UID、Windowsは現在SIDのDACL・remote拒否とpeer PID世代で相手を認証する。
管理サービスと転送・接続プロセスの間の制御メッセージ（`service_transport.send`）と、資源のイベント列（`ResourceBroker.emit`）の種類と形は`service_wire.py`が定義し、依頼・応答・発生通知の分類を同モジュールのdocstringに記録する。
発行側と消費側は種類名を直接書かずに同モジュールを参照するため、`service_wire.`で検索すれば両端を列挙できる。

世代交代の各時点で受付可能と判断する信号と、旧世代との区別は次のとおり（`agent-basics:design-standards/references/runtime-services.md`「常駐サービス設計」の世代交代の例に対応する）。

- 予約直後: `reserve`は`generations.json`へ`ready`が偽の項目を足すだけで、受付先（`current`）は旧世代のまま。
  転送側は旧世代へ接続する。
- 起動後・公開前: 新世代は受付を始めてから`<generation>.json`に接続先を置く。
  起動した転送側は接続し、内部操作`ping`の応答の`generation`が自分の起動した世代と一致したときだけ受付可能とする。
- 公開後: `publish`で`current`が新世代へ移る。
  旧世代は退役できる時点で既存の接続へ`redirect`で新しい受付先を渡し、`redirect_ack`を受けてから接続を外す。
- 退役後: `retire`は`current`でない世代を`retired`にし、その世代は受付先へ戻らない。

世代は世代名と、プロセス識別（PIDと起動世代）で区別する。
所有移譲と初回旧stdioの限界は`docs/development/design-agents-server-service.md`に記録する。

## 判定を確定する前に確認すること

- 各状態資料の表で「更新できる主体」が2つ以上ある状態は、関係する全コンポーネントの処理フローを網羅して確認した上で挙動を確定する。
- MCPサーバーのメモリー上にのみ存在する状態はMCPサーバー自身しか更新できず、`atk` CLIやフックから更新できない。
  そのため、その状態に依存する判定処理がCLI経由の操作でも不整合を起こさずに成立するかを確認する。
- 新しい状態を設計する際は、状態の表現形式を1つに集約する。

## 本書の更新が必要になる変更

以下を変更する場合は、該当する状態の資料を更新する。

- 各状態資料の表に記載された状態について、基準となる保存場所、読み取りを担当する主体、または更新可能な主体を変更する場合。
- 状態ディレクトリ配下に新しい種類のファイルを配置・追加する場合。
- MCPサーバー、`atk` CLI、フック、statuslineのいずれかに対して、既存の共有状態を読み書きする処理を新たに追加する場合。

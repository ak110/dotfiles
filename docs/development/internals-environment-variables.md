# hookと実行基盤の環境変数

## 環境変数の一覧

配布物内で完結する環境変数（`AGENT_TOOLKIT_<PURPOSE>`形式）の一覧を示す。
変数名の読み書き処理について、private-notesは`agent_toolkit/_common/private_notes.py`が管理する。
委譲先を示す印と委譲元の識別子は`agent_toolkit/_common/delegated_session.py`が管理し、その他の処理はこれらが提供する定数や関数を利用する。

- `AGENT_TOOLKIT_PRIVATE_NOTES`: `atk wi`が管理するリポジトリのルートパス（未指定時は`~/private-notes/`）。
  `AGENT_TOOLKIT_CONFIG_PRIVATE_NOTES`は解決に使わない。
  設定コマンドはこの誤記を見つけると正規名を案内する。
  `atk run-skill --isolated-private-notes`は正規名で隔離先を子に渡す。
  子が解決した先と親が実行記録に保存した先が一致する場合だけ、報告を保存する。
- `AGENT_TOOLKIT_PLAN_SAVE_EVIDENCE`: レーン統合が起動する標準の計画保存にだけ渡す内部変数。
  保存したバンドルとローカルcommitの照合用の記録先を指定する。
- `AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV`・`AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV`: Claudeの共有接続envを上書きする複数行の`KEY=VALUE`。
  設定の確認時は秘密値だけを伏せ、起動時は`_common/env_values.py`で読み取る。
- `AGENT_TOOLKIT_CONFIG_WEEKLY_RESEARCH_X_ENV`: Xの共有接続envを上書きする複数行の`KEY=VALUE`。
  設定の確認時は秘密値だけを伏せ、起動時は`_common/env_values.py`で読み取る。
- `AGENT_TOOLKIT_STOP_GATE_DEBUG`: デバッグ出力用フラグ。
- `AGENT_TOOLKIT_ALLOW_ISOLATED_ALLOCATION_REVIEW`: `AGENT_TOOLKIT_STORAGE_ROOT`で保存先を隔離した管理サービスで、既定では無効な期間配分の自動見直し（`allocation-review`）を明示的に有効にする（値`1`）。
  `service_forward.ensure_service`が管理サービスの環境へ引き継ぐ。
- `AGENT_TOOLKIT_HOOK_PAYLOAD_DUMP`: 受信したpayloadのダンプ出力先。
- `AGENT_TOOLKIT_RESTART_SPEC`: AWI処理の常駐実行で、次に起動するセッションの指定情報を起動側処理へ渡すための一時ファイルパス。
- `AGENT_TOOLKIT_DELEGATED_SESSION`: Claude Code（backend）の委譲先として起動したセッションであることを示す印（値`1`）。
  委譲先であるかの判定（`is_delegated`）は、この印または後述の`AGENT_TOOLKIT_OWNER_SESSION`のいずれかを保持している場合を対象とし、常駐実行の終了保証を最上位セッションに限定する判定などに使用する。
- `AGENT_TOOLKIT_OWNER_SESSION`: 委譲先が取得または作成した計画バンドルの所有元として記録する、委譲元セッションの識別子。
  `agents_server`が起動した子セッションのみが保持するため、Codex backendの委譲先を含めてメイン向けの入口の起動の案内の追加を省略する判定にも使用する。
- `AGENT_TOOLKIT_STATUS_HOST_SESSION`: CodexのMCPとCLI backendの委譲先に渡す共有状態の書き込み主体の識別子。
  実会話IDとの対応は`hosts`索引に保存し、Antigravityの実会話IDは新しい委譲先へ継承しない。
- `AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND`: `agents_server`がClaude backendおよびCodex backendの委譲先へ渡す起動区分（`delegate`、`explore`、`shell`、`write`）。
  Function hooks moduleは参照しない。
- `AGENT_TOOLKIT_SLOT_PRIORITY`: `agents_server`が`exec`の`担当種別: CI修正担当`の起動本文から導き、Claude・Codex・CLI turnの委譲先のプロセスへ`1`を渡す。
  直接pytest（共通pytestプラグイン）、`atk run-script verify-command`、commitの枠取得、`scripts/pyfltr_precommit.py`が読み、pyfltrの共有実行枠と少数の試験の専用枠を優先で要求する。
  pyfltr自身が枠を選ぶ実行（先頭の引数がpyfltrの`pyfltr run --short-static`と、統合時検証でpyfltrに枠を任せる工程）はこの値を読まないため、優先されない。
  その実行で優先が要るときは、pyfltrへ`--slot-priority`を明示する（この場合は枠外の実行をせず、共有実行枠を優先で要求する）。
  値はCI修正担当のプロセスの環境にあり、担当の終了で消える。
  CI修正担当がさらに起動する担当へは渡さない（`child_environment`が環境から除く）。
  `atk lane integrate`は、CI修正担当を起動したレーンの印（所有登録と同じ場所の`<レーン>.ci-fix`）があれば、統合時検証の子へ同じ値を渡す。
  この印はファイルで、レーンの回収で消える。
- `AGENT_TOOLKIT_PROVISIONAL_EXCLUDE`: `agents_server`が起動本文の行頭の`先行適用から除くWI: <WIのファイル名>`の行から導き、Claude・Codex・CLI turnの委譲先のプロセスへ空白区切りのファイル名を渡す。
  `_hooks/provisional.py`の`changes()`がこのWIを先行適用の配布から除くため、起動時（`rules_context.py`）・発話（`user_prompt_submit.py`）・ツール呼び出し（`pretooluse/dispatch.py`）のどの通知にも載らない。
  案を見せずに影響を洗い出す担当（`agent-toolkit:implement/SKILL.md`「手戻りの大きい判断の事前確認」）へ、検討中のAWIの方式を届けないために使う。
  ファイル名の形が1つでも合わない行は無視する。
  その担当がさらに起動する担当へは渡さない（`mcp_environment`の継承しない名前に含める）。
- `AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT`: CodexとClaudeの起動側が開始・再開時に選んだagent-toolkitの配布ルートの絶対パス。
  CodexではApp Serverの子環境と内側MCPへ渡し、hookの通知が示す資料のパス、終了工程の手順書の解決、CLI案内が同じ実体を使う。
  hookは実体とplugin識別を検証し、不正な明示指定を診断する。
  無指定時はhook自身の配布物を使う。
  新しい会話への一般的な環境継承では除去し、起動側が選んだ値を設定する。
- `AGENT_TOOLKIT_CALLER_PLUGIN_ROOT`: `agents_server`の転送側が、接続元のCLIの配布物の絶対パスを呼出元の環境に入れて管理サービスへ渡す（継承した値は上書きする）。
  受付中の管理サービスの世代は接続元のCLIのバージョンと異なる場合があり（世代選択の条件は`design-agents-server-service.md`）、そのときの委譲先は委譲元と異なるバージョンのCLIで動く。
  委譲元が委譲先でないとき、管理サービスは接続元CLIと自分の配布物のバージョンを比較する。
  異なれば委譲元の起動部分を委譲先へ伝え（`caller-runtime`）、委譲元がやり直す検査を委譲元のCLIで行わせる。
  この変数を渡さない転送側からの接続では委譲元のCLIのバージョンが分からないため、明示された委譲元の起動部分か委譲元での実行結果を使うよう案内する。
  その結果を得られない場合は合否を確定せず、委譲元へ同じ原稿と引数で再実行する操作を返すよう案内する。
  検証用の起動が本来の名前空間へ開発用の配布物の世代を公開する原因は、別のAWIで扱う。
- `AGENT_TOOLKIT_PROCESS_LOOP_MCP_ROOT`: 通常のClaudeのオーケストレーターを起動する時点で確認した公開済み配布物の絶対パス。
  通常のClaudeのオーケストレーターのMCPと対象の管理操作は、実会話IDがオーケストレーターの会話IDと一致するときに通常の管理領域の受付世代を優先する。
  受付世代がない場合に限り、この配布物を接続候補にする。
  対象の管理操作は `atk agents` の `list`、`show`、`wait`、`start`、`send-message`、`kill`、`stop` の実行に限る。
  `notify` や `--help`・`-h`・`--schema` を指定した表示では、この配布先を選択しない。
  明示隔離と更新用の起動経路は変えない。
- `AGENT_TOOLKIT_PROCESS_LOOP_CONTROL_ROOT`: 状態ホームを移したオーケストレーターに、移行前の巡回制御ファイルを読むためランチャーが渡す絶対パス。
- `AGENT_TOOLKIT_PROCESS_LOOP_MIGRATION`: 状態ホームを移したオーケストレーターに、旧側の受付と操作対象の旧レーンを識別するためランチャーが渡す内部値。
  MCP転送は移行の予約と再開したオーケストレーターの会話が一致した場合に、対象の旧レーンへの `show`・`send_message`・`kill` だけを旧側へ転送する。
- `AGENT_TOOLKIT_PROCESS_LOOP_ACTIVE_MIGRATION_HOME`: 移行に成功したランチャーが同じ稼働中の次回起動で使う移行先の状態ホーム。
- `AGENT_TOOLKIT_PROCESS_LOOP_INSTRUCTION`: 常駐実行がセッション起動時に渡す追加指示の本文。
  `rules_context`が委譲先を除くメインセッション開始時のコンテキストへ配置する。
- `AGENT_TOOLKIT_SESSION_START_INPUT`: process-loop・run-skillが渡す起動元、スキル、モードと可変入力のJSON。
  SessionStartがメインへ機械生成標識付きで配送し、委譲先の環境継承とテスト環境では除去する。
  Claudeの出力上限を超える場合はmanaged-tempの原本参照を配送する。
- `AGENT_TOOLKIT_RUN_SKILL_ID`: run-skillが子へ渡す実行識別子。
  明示隔離した実行の識別子は`isolated-`で始まる。
  子はこの値に対応する起動入力と実行記録を使う。
- `AGENT_TOOLKIT_STORAGE_ROOT`: agent-toolkit自身の保存先（状態、設定、データ、キャッシュ、private-notes）をすべてこの絶対パスの配下へ付け替える。
  `AGENT_TOOLKIT_PRIVATE_NOTES`の指定はこれより優先し、HOME・XDG・`LOCALAPPDATA`はこれに従う。
  解決は`_common/storage_locations.py`が持ち、試験の隔離はこの変数を除く。
- `AGENT_TOOLKIT_TEST_ISOLATION`: 試験の隔離が設定し、子プロセスへ継承する標識。
  この標識か、pytestが試験中に設定する`PYTEST_CURRENT_TEST`があるときは、agent-toolkit自身の保存先が実ユーザーの位置（環境変数に依らず求めたOSアカウントのホームの既定の配置）へ解決されると拒否する。
- `AGENT_TOOLKIT_ALLOW_USER_STORAGE`: 実ホストを意図して使う試験の補助（`host_environ`・`restore_host_environment`）だけが設定し、実ユーザーの保存先への解決の拒否を外す。
  ユーザーの通常の操作では設定しない。
- `AGENT_TOOLKIT_SERVICE_READY_UNBOUNDED`: `agents_server`の転送側が管理サービスの起動後に待つreadyの期限（30秒）の判定を外す。
  試験の隔離（`agent_toolkit._testing.isolation`）が全試験へ`1`を設定し、子プロセスへも継承させる。
  負荷で延びた起動が試験の目的と関係しない期限で失敗しないようにするためで、サービスの終了の検出は残り、ハングはpytestの打ち切りで止める。
  ユーザーの通常の操作では設定しない。
- `AGENT_TOOLKIT_RUNTIME_DATA`: 配布ルートの外側に配置する共有依存環境の保存先。
  起動処理がパスを確定し、委譲先へも明示的に引き継ぐ。
- `AGENT_TOOLKIT_RUNTIME_ENVIRONMENT`・`AGENT_TOOLKIT_CALLER_UV_PROJECT_ENVIRONMENT`: 起動処理が選定した依存環境、および呼び出し元の`UV_PROJECT_ENVIRONMENT`を保持する内部値。
  子プロセスへ渡す環境を整える処理が、環境変数の復元後にこれらを除去する。
- `AGENT_TOOLKIT_LAUNCH_RESTORE`: 起動処理によって変更された環境変数の変更前後の値を保持する内部JSON。
  `plugin_environment`が記録し、`inherited_venv`が現在値と記録値の一致する項目のみを復元した上で記録を除去する。
  起動後に外部から変更された値は維持する。
  固定Git hookの起動では仮想環境の除去前の値を記録し、既存hookへの転送時だけ呼び出し元の探索環境を復元する。

- `AGENT_TOOLKIT_COMMIT_CLAUDE_ROOT`・`AGENT_TOOLKIT_COMMIT_CLAUDE_UV`: ClaudeのSessionStartが、その会話で使う配布ルートと`uv`をBash環境へ渡す。
  会話の再開や圧縮でSessionStartが繰り返された場合も、環境ファイルの名前の順序にかかわらず、最後のSessionStartが書いた値を使う。
  共用のGit hookラッパーはこれらを読み、会話に対応する配布物を起動する。
  既存Git hookへの転送時はこれらを除去する。
  設定済みの配布先から起動スクリプトかGit hook本体が消えた場合だけ、その担当の`AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT`に両方があればそちらを使う。
- `AGENT_TOOLKIT_COMMIT_CLAUDE_PYTHON`・`AGENT_TOOLKIT_COMMIT_CLAUDE_PREPARED_PYTHON`: WindowsのClaudeが使うPythonのパス。
  SessionStartは、ベースPythonと準備済みの依存環境のPythonをBash環境へ渡す。
  共用のGit hookラッパーは、実行可能なネイティブランチャー、準備済みの依存環境のPython、ベースPython、従来のuv起動の順に選ぶ。
  準備済み環境のPythonと現在の依存環境が一致する場合だけ、使用中ロックを取得して同じプロセスでGit hookを実行する。
  既存Git hookへの転送時は両方の値を除去する。

ホストが規定する以下の環境変数は、`agent_toolkit/_common/host_homes.py`の関数のみが参照する。

- `CLAUDE_CONFIG_DIR`: 空でない絶対パスが指定されている場合はClaude Codeの設定ディレクトリとして使用し、それ以外は`~/.claude`を使用する。
  Function hooks module（`hooks/session_exit.ts`）も同一の規則で解決する。
- `CODEX_HOME`: 空でなければCodexのホームディレクトリとして使用し、空または未設定の場合は`~/.codex`を使用する。

Claude Code公式の`CLAUDE_CODE_EXPERIMENTAL_CODE_MODE`は対応する対話ターミナルの通常起動で有効にする。
Agent SDKを使う`claude_options.py`は接続環境と親設定を合成した後に`0`を指定し、通常起動の`1`をSDKへ継承しない。
Claude Codeが起動の種類として設定する`CLAUDE_CODE_ENTRYPOINT`は、SessionStartの`rules_context.py`が読み、`sdk-cli`（`claude -p`の起動）を画面のない起動として扱う。
対話の`cli`、agents_serverの委譲先の`sdk-py`、未観測の値と未設定は画面のある起動の文面のままにする。
Claude Codeはユーザー設定（`~/.claude/settings.json`）の`env`をプロセスの環境変数より優先する（2026年12月1日、2.1.333で観測）。
このため起動ごとに変える値はプロセスの環境変数ではなく`--settings`の`env`で渡す。
ラッパー（`pytools/agent_launcher.py`）と巡回のオーケストレーター・可用性判定・`atk run-skill`の起動では、`_atk/claude_code_mode.py`の`settings_env`で`claude_code_mode`の値を渡す。
起動ごとの層を持たない素の`claude`のために、`claude_code_mode`の保存時とメインのSessionStartで、ユーザー設定に同じキーがあれば値をそろえる。

会話内パネルのeffort操作は、`$.session.id()`の実会話IDを`process.run`の`CLAUDE_CODE_SESSION_ID`へ渡す。
`effort_requests.py`の既存の呼び出し元セッション・直接の親の判定を使い、対象担当のIDを呼び出し元として渡さない。

Antigravity・OpenCodeの委譲先とAntigravityのオーケストレーターを起動するときは、親の会話環境を除去した後に`AI_AGENT=1`を設定する。
親のホスト名は継承せず、端末上でもエージェント実行と判断できるようにする。

Windowsでは、atkがagyを起動するすべての箇所（委譲先の`agy acp`、オーケストレーターと可用性判定、`agy models`、`agy -p /usage`）で`AGY_CLI_DISABLE_AUTO_UPDATE=true`を加える。
環境は`_common/antigravity_cli.py`の`launch_environment`で作る。
agyの更新確認（`agy --bg-updater`）はコンソールを持たずに`agy --version`を起動し、そのコンソールが既定の端末（Windows Terminal）へ引き渡されて新しいタブが前面に出るためである。
起動フラグは孫の起動へ届かず、値は`1`では止まらない（2026年12月9日、agy 1.5.27で観測）。
止めた分の更新は`update-dotfiles`の`setup_agy_cli`が`agy update`で行う。
Linuxでは自動更新を残す。

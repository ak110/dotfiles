# 実ブラウザーの試験とコマンド

守る結果: 普段の利用環境を汚さずに隔離環境で実描画と保存結果を確かめ、ユーザーが迷わず判断・操作できる画面品質を保つ。

## atk serveの画面と実ブラウザー

画面・通知の変更では、`docs/development/concepts-user-entrypoints.md`の「ユーザー像」に照らした要素表を検証結果のファイル（`agent-toolkit:exec-review/SKILL.md`「検証結果の書き方」）に置き、`実行レビュー`の証拠にする。
要素表は、足す・変える・消す要素と、同じ操作群の要素（画面を作り直す時は全要素）を1要素1行とし、列は「要素」「使う人がその要素で行う判断か操作」「常時表示・開閉・画面外の別」「対応を求める手段（UWIだけか）」とする。
判断か操作を名指しできない要素は置かない。

画面の配置は次に従い、実装前と`UI/UXレビュー`で通常幅・狭幅を同種画面と比べる。
画面と通知（`atk serve`の画面とWeb Push、フックが出す画面）を作る・直す前と、その委譲・レビューの起動では、`docs/development/concepts-user-entrypoints.md`の「ユーザー像」「画面の表示」と本節の絶対パスを、画面の方針を書いた資料として渡す。
`ui-ux-review`の起動時は、前者を`ユーザー像`に、本節を起動コマンドかURLとともに`検証環境`に書く。

- 端末間の設定差を見逃さないよう、端末ごとの比較・編集は切替ドロップダウンで隠さず1端末1行で並べる（一覧フィルター・狭幅移動・単一作成先選択は除く）。
  同じアカウントの複数の端末の値は1つにまとめ、合算できないときは理由を添える。
- 画面に出す値は、CLIと同じ表記・条件にする（CLIに出ていることは、画面へ足す理由にしない。WIの件数だけは`docs/development/concepts-user-entrypoints.md`「画面の表示」の3つにする）。
  件数・状態・案内は操作対象の近くに置き、取得失敗では影響する対象と取れる操作を示す。
- WIファイル名だけを太字にせず、詳細題名は本文以上のサイズにし、狭幅の折り返しで状態や閉じる操作を覆わず、同じ役割のUIコンポーネントは既存の配置・余白・文字階層を使う。
- ページや区画の操作ボタンと端末ごとの入力欄は右端、左は見出しと読む情報に使う（狭い幅の一覧へ戻るボタンのような移動の操作は除く）。
- 設定の行は意味の近い項目を隣に並べる。
- 隠すと判断や操作が速くなる長い内容だけを折り畳み、常に使う操作や短い情報は題名や操作の行へまとめる。
- 表は列ごとの典型的な長さで幅を割り当て、短い値は長文の列の幅を奪わないよう別の列の補足へまとめ、同時に値を持たない列は1列にまとめる。

### 画面の作成と検収

`agent-basics:ui-ux-standards`「作成時の判断」「完了前の実描画確認」を`atk serve`へ当てる手順である。

- 作成時は、本節冒頭の要素表の行に加えて、足す要素ごとに入る操作の群と、処理中・失敗・空での表示を同じファイルに書いてから実装する。
  間隔・整列は`static/app_ui*.css`のコンポーネント（`ui-stack`・`ui-actions`・`ui-split`・`ui-notice`・`ui-dialog`など）と余白のトークン（`--space-*`）に持たせ、画面別のCSS、IDセレクター、JSの`style`操作で間隔と配置を書かない。
  ボタンは役割（主な操作・補助・取り消せない操作・閉じる）で選び、役割とコンポーネントの対応は`static/app.css`の`.button-primary`の直前のコメントにある。
  ほかのコンポーネントの使い方は`static/app_ui.css`・`static/app_ui_parts.css`の定義直前のコメント、層の順序は`static/app.css`の先頭、処理中の表し方は`static/common.js`の`setBusy`にある。
  操作の結果の出し方は、成功が`static/notice.js`、処理中・警告・失敗が`static/operation.js`のコメントにある。
  使うコンポーネントはこれらのコメントで探し、合うものがなければ画面の側で補わずコンポーネントを足すか広げる。
  自動チェック（`assets_layout_guard_test.py`）はコンポーネントの外の間隔、IDセレクターでの配置、`style`の直接操作を全件で数え、例外を許す一覧を持たないため、1件でもあれば失敗する。
  面と行の余白は、区画・読む本文・一覧の行・値の表の行の4つの型から選ぶ。
  間隔を持つコンポーネントを1か所のためだけに足すと、同じチェックが失敗する（画面の骨組みを除く）。
- 検収では、本書「手動検証の公開操作」の起動か既存のPlaywright試験で次の条件を描き、要素・幅・状態ごとのキャプチャーと、実際に測った間隔・外寸の値を証拠にする。

| 観点 | `atk serve`で確かめる条件 |
| --- | --- |
| 群の間隔 | 変えた操作群の隣り合う間隔を`getBoundingClientRect()`で測り（`ui-actions`は`agent_toolkit._testing.serve_layout_guard`の`ACTION_GAPS_SCRIPT`で入れ子を畳んで測れる）、群の内側どうしと、足した要素の両隣が等しいか。ラベルと欄（縦と横）、欄と補足、見出しと中身は、画面の試験の終わりに出ている分だけ`GROUP_GAPS_SCRIPT`が隣の組との間隔と比べるため、足した画面は狭い幅でも試験の最後に開いておく |
| 幅と表示設定 | 1280×800と320×640（狭い幅の一覧と、低い画面のダイアログ）、変えた画面の配置が切り替わる境目（`@media`・`@container`の幅。多くは768pxと769px）の前後、ライトとダーク。狭い幅は、Playwrightの`has_touch`と`is_mobile`でスマホとしても描く（幅を狭めただけでは、スマホだけの表示の`hover: none`と`pointer: coarse`が出ない） |
| データ | 長いリポジトリ名・WIファイル名・モデル名、0件と大量件数、長い会話 |
| 状態 | 同期・再取得・保存の処理中、保存失敗のダイアログ、空の一覧、開閉の前後、縦スクロールバーの有無で外寸と位置を比べる。失敗の文が枠の幅で折り返し、スクロールなしで読めるか |
| キーボードと押下 | Tabの順、Escapeで閉じた後のフォーカスの戻り先、処理中のフォーカス、ダイアログ内のラベルと余白の押下 |
| 押した結果 | リンク・ボタンを足すか変えた時は、試験で実際に押し、最後の結果（保存された中身、開いた画面）まで確かめる |
| 同種の画面と情報量 | 同じ役割のUIコンポーネントをWI・レビューの記録・セッション・設定・利用枠の各画面と並べて比べ、要素ごとの判断か操作を本節冒頭の要素表で確かめる。スクロールバーを表示し（Playwrightは起動時に`ignore_default_args=["--hide-scrollbars"]`）、あふれる量のデータで下へ送った後の全画面（エージェントとprocess-loopを含む）も並べ、残る部分を`docs/development/concepts-user-entrypoints.md`「画面の表示」と比べる |

既存の画面試験（`browser_layout_stability_test.py`の状態変化、`browser_shell_layout_test.py`のツールバーと文字の下限など）は、試験を足した操作だけを見る。
変えた操作に当たる試験がなければ、代表操作として上の観点の試験を加える。

UI・ブラウザー経由のサーバー処理・静的資産・実ブラウザー試験を変えたら、`make test-browser`と同条件で影響操作を確かめ、代表操作をテストの入力とassertionへ対応付け、表示と最終の保存結果を区別して検収する。

#### managed-tempの表示確認と画面試験の通信

`ui-ux-review`などで表示だけを確かめる時は、対象worktreeのルートから元の順序だけで動かす。
レーンの受入では本書「レーンのブラウザー受入」のとおり3通りで確かめる。
共通プラグインが隔離と`shared_serve_browser`を用意する。
`screen_harness`を使う一時ファイルでは、`browser_shell_layout_test.py`と同じく`_browser_fixture`と`_screen_harness_fixture`をインポートする。
試験に`@pytest.mark.browser`と`@pytest.mark.asyncio(loop_scope="session")`を付ける。

```text
uv run --frozen pytest -c pyproject.toml --rootdir . -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin -m browser --screen-orders=as-is <一時ファイルの絶対パス>
```

画面の試験は、ユーザーの環境でだけ失敗する操作を見逃さないよう、何も指定しなければ通信の暗号化を有効にして動く。
応答は、サーバーの側（隔離したデータや、関数の差し替え）で用意する。
ブラウザーの`route`でしか作れない応答の遅れや失敗を試す時だけ、`agent_toolkit._testing.serve_browser_transport`の`@routed_responses`を付けて暗号化なしで動かす。
ほかの理由で暗号化できない時は`@pytest.mark.plain_transport("<理由>")`を付ける。

#### 画面試験の実行環境

`再取得`を押して失敗から回復する試験では、画面の自動の読み直しでボタンが先に消えないよう、`serve_browser_support.py`の`retry_pressed`で、押した後の要求から応答を回復させる。
画面の大きさだけが違う確認は、起動を繰り返さないよう、`parametrize`で分けずに`serve_browser_support.py`の`_at_viewport`で1つの試験の中で順に行う（保存した内容、止めた時計、呼び出しの回数が次の大きさの確認に影響する試験は分ける）。
レーンは本書「レーンのブラウザー受入」に従い、全量と取り込みの判定はCIの`browser-e2e`に任せる。

- Linuxの実ブラウザー試験はCIと同じ固定のフォント（`agent_toolkit/_testing/browser_fonts.py`）だけで描き、取得できないときに試験が示す取得のコマンドを実行してから再実行する。
- Chromium本体は、`-m browser`のpytestが始まる前に、共通プラグインがユーザー領域（`~/.cache/ms-playwright`など）へ導入する。
  試験の外で使う時や、導入できずに試験が止まった時は、エージェントが`uv run --frozen playwright install chromium`を実行する（sudoもユーザーへの依頼も要らない）。
- システム依存の導入（`playwright install --with-deps`、`make setup-browser`、`make setup-pwsh`）は、ホスト環境の無断変更を防ぐため端末所有者の初期セットアップに任せ、エージェントは認可なしにシステム設定を変えない。
  前提がなければ認可済みの使い捨て環境か、プッシュしたブランチのCI（`browser-e2e`）で確かめ、どちらもできないときだけ不足と未実施の検証を報告して導入を依頼する。
- 手動描画は空の一時領域と空きポートで起動し、インポートの前にホームと状態を隔離する。
  WI・計画・セッション記録・キャッシュの実体が一時領域にあることを確かめ、領域外のパスや実リモートを拒否し（CLIの現行・旧形式の設定も同じ）、Web Pushとホストを操作する週次処理を起動しない。
  時刻表示を変えたら前日・日付またぎ・冷却を含むデータで確かめる。
  描画はブラウザーツールか既存のPlaywrightで観測し、止め方は本書「手動検証の公開操作」に従う。
- 失敗時はpytest末尾かCIジョブ要約の「ブラウザー試験の失敗」から証拠の所在を読み、`failure.txt`と`*-trace.zip`で操作を調べる。
  要求の応答や画像の表示が遅れた時は、`*-requests.json`で、サーバーが本文を送り終えた時刻、要求の開始時に応答中だった要求、画像の状態と受信の時刻を比べる。
  応答を始めるまで1秒を超えた要求には、その時にサーバーが待っていた箇所が`server_while_waiting`にある。
  サーバーが応答を返し始めていない要求（`head_sent`がない）が待っていた箇所は、`*-server.txt`のタスクとスレッドの呼び出し履歴で調べる。

CIの画面試験（`browser-e2e`）の失敗は、認可済みの使い捨てVMで再現する。
失敗したジョブと同じバージョンのUbuntuで、一般ユーザーとして動かす。
`.github/workflows/common-checks.yaml`の共通の環境変数と`browser-e2e-shards`の環境変数を設定する。
失敗したコミットの`.github/actions/ci-browser-e2e/action.yml`を開き、uvの導入からChromiumのインストールまで、同じ順とオプションで実行する。

- 個別の試験は`uv run pytest -m browser <試験ファイル> -o addopts='' -p no:cacheprovider -p agent_toolkit._testing.pytest_plugin`で実行する。
  `addopts`を空にしないと既定の並列実行が残り、起動準備が時間切れになることがある。
- 試験単位の時間切れや分割に関わる失敗は、`PYTEST_TIMEOUT=90`と`PYTEST_REPORT_FAILURES_IMMEDIATELY=1`を加えて再現する。
  失敗したコミットで`agent-toolkit/agent_toolkit/_atk/serve`全体を対象にし、`-n 4 --dist=worksteal`を付ける。
  `--test-shard=<番号>/<分割数>`には失敗したジョブ名の括弧内の値をそのまま使う（例: `browser-e2e (4/4)`なら`--test-shard=4/4`）。
  CIのジョブのログの、準備の各段と試験の所要、最後に動いていた試験を、手元の同じ分割と比べる。

### レーンのブラウザー受入

手元では、直している操作の試験だけを、pytestのnode ID（5件まで）、`-k`、試験が5件以下のファイルのどれかで指定して動かす。
6件以上になるファイル全体は、CIの`browser-e2e`で確かめる。
`ci-lane/*`で省かれる変更では、マージキューの候補で初めて動く（条件は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「CIで持つ検証」）。
並んだ担当がまとめて動かすとホストのCPUを使い切るため、レーンでファイルかディレクトリを指定し、選ばれる試験が6件以上になると、共通プラグインが断る。
全量の`make test-browser`と同じ開発モード、マーカー、検証プラグインを使う。

レーンで動かすと、同じ試験を、操作の直前と操作の間に更新を届ける順序（`update-first`）と、読み取りの応答が遅い順序（`slow-reads`）でも動かす。
手元で合格してCIでだけ不定期に失敗する試験は、多くがこの順序で再現する。
足した試験と、変えた操作に当たる試験は、`実行レビュー`の前に3通りとも合格させる。
レーンの外では`--screen-orders=all`で同じ順序を動かし、元の順序だけを動かす時は`--screen-orders=as-is`を付ける。
順序を変えると確かめる内容が成り立たない試験（更新が届く前の古い画面で押す、要求の数を数えるなど）だけに、`@pytest.mark.without_screen_order("<動かさない順序>", "<理由>")`を付ける。
よくある理由の印は`agent_toolkit/_testing/screen_order.py`にある。
付ける前に画面のコードを追い、描き直しが使う人の操作を妨げるなら画面を、待つ合図が足りないなら試験を直す。
待つ合図は`serve_browser_support.py`にあり、WIの画面で操作を始める前は`_wait_connected`、隠れた画面の内容を見る前は`_UnansweredReads`の`wait_followed`を使う。
自動消去・自動再送・短い期限より前の表示を確かめる試験は、画面を開く前に`_pause_clock`で時計を止め、応答の保留には`_hold_route`を使う。

1つの入力を3通りで確かめるには、順序を含めずに`'ファイル::試験[True]'`のように指定する。
`'ファイル::試験[update-first-True]'`のように順序まで指定すると、その順序だけを再現する。
操作例4（`.claude/skills/develop-dotfiles/references/verification-execution.md`）の初回は、同じ指定に`--collect-only --screen-orders=all`を加える。
`-k`を使う場合も、必要な入力ごとに3通りがそろうことを確認する。
収集だけの時はレーンでも既定が`as-is`になる。

## 試験と代表操作

| 目的 | データ・代表操作・結果 | 既存テスト（`agent-toolkit/agent_toolkit/_atk/serve/`配下） |
| --- | --- | --- |
| WIの登録・回答・編集・状態変更と外部更新時の入力保持 | 隔離WIを開き本文を編集・保存し、表示と保存本文・状態を確かめる。画面制御だけの代用と製品更新・実保存の保証を区別する | 登録は`browser_wi_creation_test.py`、編集・状態変更は`browser_wi_mutation_test.py`。共有フィクスチャは`agent-toolkit/agent_toolkit/_testing/`の`serve_browser_support.py`（ブラウザーと試験用アプリの起動）、`serve_browser_harness_support.py`（画面の試験の補助）、`serve_browser_wi_support.py`（WIの合成データ） |
| 計画の選択・本文・図・変更反映 | 一時計画を一覧から選択し、本文更新後の描画を確認する | `browser_plans_test.py` |
| 保存済み会話の一覧・検索・選択・発話とツール入力 | 両エンジンのフィクスチャを使い、会話を検索・選択して内容を確認する | `browser_sessions_test.py` |

## 手動検証の公開操作

| 対象 | コマンド・場所 |
| --- | --- |
| 製品の`atk serve`を合成データで隔離起動する | 空のディレクトリを先に作り、`uv run --frozen python -m agent_toolkit._testing.serve_browser_manual cli <その空のディレクトリの絶対パス> --port <空きポート>`。`http://127.0.0.1:<空きポート>/`を開く。中身のあるディレクトリは拒否される |
| 製品のCLIを通さず、画面の試験と同じ試験用アプリを合成データで起動する | 同コマンドの `cli` を `fixture` にした形式（空のディレクトリの要件と確認先は同じ）。2台目のホストは応答を合成し、`ssh`は記録して失敗する代わりに置き換えるため、起動ログに接続の失敗が出る |
| 短い表示の観測（共有の実行枠を待たない） | 上の`fixture`の形式で起動し、`uv run --frozen playwright screenshot --viewport-size 390,844 --wait-for-timeout 2000 http://127.0.0.1:<空きポート>/<画面のパス> <保存先.png>`で撮る。操作を伴う観測は同じ起動先へPlaywrightのスクリプトから接続する。Linuxでは表の後の例の形にまとめる。必須の画面試験（`-m browser`）の代わりにはしない |
| Chromiumのシステム依存、Ubuntu/Debian用PowerShell | `make setup-browser`、 `make setup-pwsh`（端末所有者向け） |
| Chromium本体 | `uv run --frozen playwright install chromium`（導入先は`~/.cache/ms-playwright`、Windowsは`%LOCALAPPDATA%\ms-playwright`） |
| Trace Viewer | `uv run --frozen playwright show-trace <trace.zipの絶対パス>` |

同じ合成データでWIの処理候補を調べるには、別の端末を開き、`cli`を起動したときと同じ作業ツリーのルートに移動する。
以下の`<D>`には、起動時に`cli`へ渡した隔離先の絶対パスを指定する。
`uv run --frozen python -m agent_toolkit._testing.serve_browser_manual atk <D> -- <atkの引数>`で、起動中の画面と同じ設定と記録を使える。

1. 上の`<atkの引数>`に`wi list --state=processable --selection-candidates --configured-repos --skip-pull --jsonl`を渡して実行する。
   `<D>/private-notes/2026/10/unknown.md`には`type`がなく、一覧が終了コード2で止まる。
2. 選定を確かめるときだけ、この隔離先の合成ファイル`<D>/private-notes/2026/10/unknown.md`だけを削除して、同じコマンドを実行する。
   `invalid.md`はUTF-8として読めず警告付きで一覧から除かれるので残す。
   終了コード0で、`example.test/team/alpha`宛てのWIが`"ready":true`で出る。

Linuxで、Playwrightのコマンドかスクリプトで画面を撮るか操作する時は、`network_isolation`を1回だけ前に置き、その中の1つのシェルで、サーバーの起動、ブラウザーの操作、停止までを行う。
同じホストで別の作業のコンテナーが起動・終了すると、Chromiumが読み込みを打ち切り（`net::ERR_NETWORK_CHANGED`）、画面の一部が欠けるためである。

```bash
uv run --frozen python -m agent_toolkit._testing.network_isolation bash -c '
  timeout 300 uv run --frozen python -m agent_toolkit._testing.serve_browser_manual fixture <空のディレクトリの絶対パス> --port <空きポート> &
  server=$!
  curl --silent --output /dev/null --retry 60 --retry-delay 1 --retry-connrefused http://127.0.0.1:<空きポート>/
  uv run --frozen playwright screenshot --viewport-size 390,844 --wait-for-timeout 2000 http://127.0.0.1:<空きポート>/ <保存先.png>
  result=$?
  kill "$server"; wait "$server"
  exit "$result"
'
```

終わった直後はサーバーの子孫が短い間残るため、終了を確かめてから一時領域を消す（後述の「止める時」）。
ブラウザーツールなど、外で動いているブラウザーから開く時は、`network_isolation`を使わない。
外部とは通信できないため、依存の同期とブラウザーの導入は先に済ませる。
`-m browser`のpytestと`make test-browser`は、共通のpytestプラグインが自動で切り離すので、前に何も置かない。

手動の起動は`timeout <秒> uv run ...`で背景に置き、直後の`$!`のPIDを控える。
止める時はそのPIDだけへ`kill`を送り、先に`ps`で控えた子孫（`uv`、`python`、`--isolated-child`付きの`python`）も終わったことを確かめてから一時領域を回収する（名前の一致では止めない）。
`atk serve`は静的資産（`agent-toolkit/agent_toolkit/_atk/serve/static/`）を起動時に読み込むため、資産を変えたら描画を確かめる前に手動の起動を止めて起動し直す。

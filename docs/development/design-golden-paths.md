# 重要経路の台帳とCIでの固定の設計記録

[設計記録の索引](design.md)

本書は、dotfilesの重要な利用経路を台帳（`scripts/golden_paths.json`）にまとめ、経路を壊す変更がCIで失敗するようにした設計と、その根拠にしたprocess-loop周りの3時点比較を記録する。
手順は`agent-basics:lock-golden-paths`に従う。
経路の一覧、持ち主のglob、試験の指定は台帳が正であり、本書へ写さない。

## 仕組み

- 台帳は`scripts/golden_paths.json`である。
  経路ごとに`summary`・`entry`・`state`・`owners`（globの配列）・`tests`（pytestのnode ID）・`formal_verification`（`.claude/skills/`の形式検証スキル名）を持つ。
  `tests`のnode IDはリポジトリのルートからの相対で、`agent-toolkit/`の外の試験も含むため、ルートをcwdにして実行する。
  複数の経路が使う中核のファイルは最上位の`shared`に置く。
- 選定: CIの作業ブランチへのpushで動く既存の影響選択（`scripts/ci_pytest_select.py`、testscopeの記録）が、記録からの変更ファイルを台帳の持ち主のglobと照合し、当たった経路の試験を選定に加える（`scripts/golden_paths.py`）。
  importの依存では選ばれない`SKILL.md`・文書・設定の変更も、持ち主のglobに当たれば経路の試験を選ぶ。
  `shared`のファイルか台帳を変えたときは全経路、どの経路にも当たらない変更では経路の試験を加えない。
  台帳の変更そのものは影響範囲を限定できない変更として全件へ戻さない（`_RESULT_NEUTRAL`）。
- 実行されなかったときの失敗:
  - 選定時: 当たった経路の試験を、そのファイルだけの分割なしの収集で見つけられなければ（収集0件、指定の不在）、経路の識別子と直し方を出して終了1（`ci_pytest_impact.sh`のstepが失敗する）。
  - 実行後: `scripts/golden_paths.py check-junit`がJUnit XMLを読み、選んだ経路の試験がskipされたか結果がなければ失敗する。
    全件の実行（master・develop・release・統合候補・PR・初回push・判定できない入力）でも、JUnitに現れた経路の試験のskipを失敗にする。
  - 指定の実在・持ち主のglobの鮮度・持ち主の一意性・形式検証スキルの実在は`golden_paths_invariant_test.py`が確かめる。
- 全件実行の条件（`scripts/ci_scope.py`）は変えていない。
  抑制コメントやskipの追加そのものを遮断する検査は置かない（迂回防止は`agent-basics:design-standards/SKILL.md`「進行を止める判定の条件」のとおり認可・安全・データ保全・公開契約の保護に限る）。
  経路の試験が実行されたかの確認は、検査が働いたことの確認として置いた。

## 機械で確かめない決まり

- 台帳に載せる経路の選択（ユーザーへの影響と継続費用で選ぶ）は判断であり、検査にしない。
  載せる・外すときは本書「外した流れ」を更新する。
- process-loopのオーケストレーター（LLM）の判断（選定、並行数、公開の時機、/interveneで伝える内容）は試験の対象にしない。
  コードはオーケストレーターの判断を置き換えない（[判断とコードの分担](design-process-loop-llm-orchestrator.md#判断とコードの分担)）。
  経路の試験は、スーパーバイザー・CLI・レーン・WIの所有などコードの契約に置く。

## process-loop周りの3時点比較

観測日は2026年12月6日。
`git rev-list -1 --before=<日時> origin/develop`で時点を特定し、git show・log・ls-tree・grepで観測した（コードは実行していない）。

| 時点 | 完全OID | 形 |
| --- | --- | --- |
| 約4週間前（`--before=2026-11-08T23:59:59+09:00`） | `235f4372ecd84914700bbd0b890760ba00192033` | 機械の常駐ループ（`_atk/wi/process_loop*.py`の15モジュール）がオーケストレーター会話を起動し、origin単位の処理所有、無進捗の再起動抑止、作業ツリーの隔離、完了検収、自己更新を持つ。オーケストレーターのAskUserQuestionはhookで拒否 |
| 約2週間前（`--before=2026-11-22T23:59:59+09:00`） | `f9ad25d7b4f153d79be67d6fd4c3b70a77904a71` | ランチャーは対話CLIの起動と再起動（連続3回の異常で終了）だけで、判断はすべてオーケストレーター（`atk-mode/playbooks/process-loop.md`） |
| 現在（作業ブランチの基点のmerge-base） | `b7c2942534aa89c90852fac2349e26ae71dec345` | スーパーバイザー（`_atk/loop/`）がagents_server上のオーケストレーターを起こし、交代させる。担当・レーン・リースの所有はスーパーバイザーの会話ID |

### 失われた・変わった振る舞いと保証

| commit | 失われた・変わったもの |
| --- | --- |
| `e7e39665e`（11-11） | オーケストレーターのAskUserQuestionを拒否するhookを撤去し、オーケストレーターが質問できる状態へ戻した |
| `dfe757772`（11-22） | 33ファイル（試験19本）を削除。処理所有、無進捗の再起動抑止、worktreeの隔離と上流同期、完了検収、自己更新・mise更新、開始前の活動猶予、Stopの自律終了hook |
| `1a475c2d1`・`bb846de4f`（12-05） | 公開をrelease branchの定時便へ移し、統合の判定を統合候補のCI全体にした（`lane_publication.py`、`lane verify-project`を撤去） |
| `73ad229c0`（12-05） | 対話CLIのオーケストレーターを撤去して常駐スケジューラーへ。交代と終了の保証（`process_loop_exit_gate.py`）と試験25本を削除 |
| `f4603a648`・`e99add79b`（12-06） | 画面からの対話を/interveneへ移し、旧記録との互換を消した |
| `34c4e6dc9`（12-06） | 状態機械、`lane-machine-interleavings`（レーンの相の全順序検査）、公開検収の試験（`publication_checks_test.py`）を含む48件（試験24本）を削除。選定・並行数・検収・公開の時機はオーケストレーターの判断になった |

### 修正commitと誤りの型

範囲は`235f4372e..b7c294253`で、`git log --full-history --no-merges`で数えた。
対象は16のpathspecで、`agent-toolkit/agent_toolkit/`の`_atk/loop`・`_atk/wi/process_loop*`・`_common/process_loop*`・`_atk/lane*`・`_atk/orchestrator*`を含む。
残りはserve・hook・testingのprocess_loopとlaneの関連、`skills/process-loop`・`skills/intervene`・旧playbook・`lane-machine-interleavings`である。
母集団は範囲の4351件、対象パスに触れたもの483件、件名がfixかrevertで始まる修正は294件（11-09〜21が45件、11-22〜28が64件、11-29〜12-04が118件、12-05〜06が67件）。
同じファイルを24時間以内に再修正したものは236件、今は残っていないファイルだけを直したものは112件。
型は件名の語群へ順に当てた主分類で、境界の誤りを含む。

| 型 | 件数 | 代表commit |
| --- | --- | --- |
| 配送・起動・冪等・交代・再開 | 58 | `b25f62812`、`4417c04e3`、`0fe9807d1` |
| レーンの統合・worktree・生成物の回収 | 50 | `548ee7ffd`、`2c2762fb6`、`21bac8d56` |
| 選定・WIの状態と記録の読み書き | 41 | `f540a4282`、`1ab7674e8`、`26a440f59` |
| 公開・CI・リリース・反映の検収 | 26 | `96fd44209`、`21d0f24aa`、`8c0495b98` |
| 停止・子プロセス・中断 | 26 | `da5bb6515`、`5502ad0aa`、`76f2a8f95` |
| 常駐スケジューラーの判断・相・周期（12-05〜06） | 22 | `ea3000d34`、`52439989b`、`b1934b355` |
| 旧記録・旧版との互換と移行 | 20 | `21fbf4b47`、`7beda7717`、`cbf75ac49` |
| ホスト・エンジン・接続の差 | 12 | `bf8a1625f`、`90a8a674a`、`94768be0e` |
| 規範・手順・文言の局所修正 | 9 | `555abaece`、`6abc7ff0e` |
| revert | 4 | `7c9ac7497`、`e6340491e` |
| 分類外 | 26 | `e7e39665e`、`e18dc7b25` |

修正の多い現存のコードは`lane_integration_input.py`（30件）、`lane.py`（28件）、`lane_integration.py`・`lane_cleanup.py`（各19件）である。
現行のスーパーバイザー（`34c4e6dc9`以後）への修正は6件だった。

### 経路と守りへの反映

- 現行のスーパーバイザーは`supervisor.py`の状態遷移だけが試験を持ち、`runner.py`・`launches.py`・`sessions.py`と、成功するhandoff・exec・リリース便の締切の伝言は試験がなかった。
  `process_loop_paths_test.py`を置き、`atk wi process-loop`の公開コマンドからスーパーバイザーの実際のループを通す（外部のagents_serverと`atk agents wait`の子だけを偽物にする）。
  経路は`process-loop-supervisor`と`process-loop-orchestration`。
- 記録の片付け（`retention.py`、2026年12月7日）は起こしの点検ごとに動き、未配達の項目が指す本文を消すと配送が壊れる。
  そのため`process-loop-orchestration`の持ち主へ加え、未配達の本文と今の世代の引き継ぎが残る試験と、`run`の起動で旧方式の記録だけが消える試験を結び付けた。
- オーケストレーターが読むスキルは作り直しのたびに書き直され（修正25件）、指示するコマンドと実装の食い違いを捕まえる守りがなかった。
  `process-loop-orchestrator-instructions`として、委譲プロンプトとスキルが指す`atk`のサブコマンドとオプションの実在を確かめる。
- レーンの統合と回収は修正が最も多く、`lane-machine-interleavings`の撤去で全順序の検査を失った。
  `process-loop-lanes`は公開入口から通す既存の試験を結び付けた。
- 選定と所有（`process-loop-selection`）は`process_flow_e2e_test.py`の通しと所有の競合の試験を結び付けた。
- オーケストレーターが質問で止まらないこと（予備調査の候補G）は、`e7e39665e`で質問できる状態へ戻した意図的な変更であり、台帳に載せない。

## 形式検証の判定

- wi-transfer: 形式検証の判定: 当てない（逐次の一覧・表示・削除で、削除の同期の競合はwi-add-syncの検証が扱う）
- process-loop-supervisor: 形式検証の判定: 当てない（`run.lock`でスーパーバイザーは1つで、起動し直しも状態をファイルだけに持つ。経路の試験で届く）
- process-loop-orchestration: 形式検証の判定: 当てる（書き手は1つだが、外部の操作の失敗・待ち・停止要求の組み合わせが多く、12月9日と10日の異常終了と止まり続けは個別の試験が届かない組で起きた）。
  `process-loop-supervisor-interleavings`を台帳から指す。
  kill時点ごとの再送は`supervisor_delivery_test.py`のクラッシュ点の試験が確かめる
- process-loop-orchestrator-instructions・process-loop-screen・hook-delivery・update-dotfiles: 形式検証の判定: 当てない（並行する更新や状態遷移を持たないか、逐次の処理である）
- process-loop-selection・wi-add-sync: 形式検証の判定: 当てる（リースとWIの同期の競合）。
  既存の`git-sync-interleavings`・`operation-approval-interleavings`を台帳から指す
- agents-delegation: 形式検証の判定: 当てる（委譲の受領と管理サービスの世代交代の競合）。
  既存の`rotation-receipt-interleavings`・`forward-reconnect-interleavings`・`service-update-interleavings`を台帳から指す
- process-loop-lanes: 形式検証の判定: 当てる（並行する統合と回収で作業を失う害が大きく、修正が最も集中し、試験は順序の一部しか届かない）。
  検証は未作成で、本作業の範囲では未達とした

## 外した流れ

- update-dotfilesのランチャーからchezmoi・post-applyまでを1本で通す確認は、pytestではなくCIのstep（`scripts/check_update_dotfiles_upgrade.py`）が持つ。
  台帳の経路の試験はランチャー・本体・post-applyの公開入口ごとの試験にした。
- process-loop画面の実描画の試験（`browser`の印）は通常のpytestで動かないため、経路の試験はAPIの試験にした。
- オーケストレーターの判断（選定、並行数、公開の時機、/intervene）は上記の理由で載せない。

## 経路を壊す変更での確認とCIの所要

確認は2026年12月6日、作業ブランチの`13d43b0e4`を基点に行った。
壊す変更は、持ち主のファイルの関数の先頭へ例外の送出を入れるか、文字列を1か所置き換える形にした。

### 経路ごとの確認（手元で同じ選定を当てた）

手元で全件を`--testscope-record`付きで実行して記録を作り、経路ごとに壊す変更を入れて`scripts/ci_pytest_select.py`を全試験ファイルへ当てた。
選ばれた経路の試験だけを実行した結果は次のとおりで、10経路とも選定の終了コードは0、経路の試験が選ばれて失敗した。

| 経路 | 壊した持ち主のファイル | 選ばれた経路の試験 | 結果 |
| --- | --- | --- | --- |
| process-loop-supervisor | `_atk/loop/runner.py`（`run`） | 2件 | 2件失敗 |
| process-loop-orchestration | `_atk/loop/supervisor.py`（`_item_line`） | 5件 | 3件失敗 |
| process-loop-orchestrator-instructions | `skills/process-loop/SKILL.md`（`--include-terminated`を実在しないオプションへ） | 1件 | 1件失敗 |
| process-loop-lanes | `_atk/lane_report.py`（`save`） | 9件 | 1件失敗 |
| process-loop-selection | `_atk/wi/lease.py`（期限の計算） | 4件 | 1件失敗 |
| process-loop-screen | `_atk/serve/process_loop_transcript.py`（`read_page`） | 1件 | 1件失敗 |
| update-dotfiles | `libexec/update_dotfiles.py`（`main`） | 10件 | 1件失敗 |
| wi-add-sync（確認時の名前は`wi-submit-sync`） | `_atk/git_sync.py`（`pull`） | 6件 | 6件失敗 |
| agents-delegation | `_agents_server/agents_wait.py`（`wait_for_result`） | 8件 | 1件失敗 |
| hook-delivery | `hooks/hooks.json`（PreToolUseのサブコマンド名） | 24件 | 1件失敗 |

`SKILL.md`と`hooks.json`の変更も、持ち主のglobで経路の試験が選ばれた。
どの経路にも触れない変更（本書の1行）では重要経路0件、台帳の変更では10経路の69件が選ばれた。

### 経路の追加（2026年12月7日）

ユーザーが別環境へWIを移すbatで使う`atk wi list --pull`・`show --all --skip-pull`・`rm --all --skip-pull`（等号付きの`--target-repo`を複数）を経路`wi-transfer`として載せた（ユーザーの要望）。
`listing.py`はprocess-loop-selectionの持ち主のため、同じ試験をprocess-loop-selectionの`tests`にも加え、どちらの持ち主の変更でも選ばれるようにした。
`show.py`の`--all`で`--target-repo`の条件を外す変更で、選定（`golden_paths.matched_paths`）が`wi-transfer`を選び、経路の試験が失敗することを手元で確かめた。

### CIでの配線の確認

- 代表の経路（process-loop-supervisor）の壊す変更: run 47668303308はfailureで終わった。
  失敗したjobはpytest-toolkitの3分割とその集約だけで、失敗した試験はすべて`process_loop_paths_test.py`の経路の試験だった。
  経路の試験がある分割3/3は記録のキャッシュが見つからず全件で実行したため、このrunでは選定ではなく全件の実行で失敗した。
  そのため、選定で選ばれた経路の試験が失敗してCIの結果に伝わる連鎖を、同じrunでは観測していない。
  選定が経路の試験を選ぶことは台帳の変更のrun、経路の試験の失敗がCIの結果を失敗にすることはこのrun、選定の判定は手元の選定試験で、それぞれ別に確かめた。
- 台帳の変更: run 47668303909はすべて成功し、各分割で重要経路の試験を選んだ（直下10件、toolkitの3分割で28件・19件・12件）。
- どの経路にも触れない変更: run 47668303512はすべて成功し、各分割の重要経路は0件だった。
- 作業ブランチ（`13d43b0e4`、記録のない初回の全件実行）: run 47664010806はすべて成功し、全件の実行でも経路の試験の実行確認を通った。

### 所要

同じ基点からの触れない変更と台帳の変更で、pytestのstepの所要（秒）を比べた。

| 条件 | 直下 | toolkit 1/3 | toolkit 2/3 | toolkit 3/3 | pytest本体の合計 |
| --- | --- | --- | --- | --- | --- |
| 触れない変更（run 47668303512） | 318 | 361 | 367 | 238 | 1053 |
| 全経路（run 47668303909） | 202 | 294 | 249 | 268 | 797 |

全経路の方が短く、触れない変更の所要が短いことは示せなかった。
触れない変更で速いままであることは、所要ではなく、重要経路の試験が0件で選ばれないことで判定する（lock-golden-pathsの終了の判定）。
経路の試験が加える69件は選定の全体（約4500件）に比べて小さく、共有ランナーでの実行ごとの所要の差がそれを上回った。
どちらの条件でも、選定の大半は記録の届かない子プロセスを起動する試験（約240ファイル）である。

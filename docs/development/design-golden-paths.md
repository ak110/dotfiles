# 重要経路の台帳とCIでの固定の設計記録

[設計記録の索引](design.md)

本書は、dotfilesの重要な利用経路を台帳（`scripts/golden_paths.json`）にまとめ、経路を壊す変更がCIで失敗するようにした設計と、その根拠にしたprocess-loop周りの3時点比較を記録する。
手順は`agent-basics:lock-golden-paths`に従う。
経路の一覧、持ち主のglob、試験の指定は台帳が正であり、本書へ写さない。

## 仕組み

- 台帳は`scripts/golden_paths.json`である。
  経路ごとに`summary`・`entry`・`state`・`owners`（globの配列）・`tests`（pytestのnode ID）・`formal_verification`（`.claude/skills/`の形式検証スキル名）を持つ。
  複数の経路が使う中核のファイルは最上位の`shared`に置く。
- 選定: CIの作業ブランチへのpushで動く既存の影響選択（`scripts/ci_pytest_select.py`、testscopeの記録）が、記録からの変更ファイルを台帳の持ち主のglobと照合し、当たった経路の試験を選定に加える（`scripts/golden_paths.py`）。
  importの依存では選ばれない`SKILL.md`・文書・設定の変更も、持ち主のglobに当たれば経路の試験を選ぶ。
  `shared`のファイルか台帳を変えた時は全経路、どの経路にも当たらない変更では経路の試験を加えない。
  台帳の変更そのものは影響範囲を限定できない変更として全件へ戻さない（`_RESULT_NEUTRAL`）。
- 実行されなかった時の失敗:
  - 選定時: 当たった経路の試験を、そのファイルだけの分割なしの収集で見つけられなければ（収集0件、指定の不在）、経路の識別子と直し方を出して終了1（`ci_pytest_impact.sh`のstepが失敗する）。
  - 実行後: `scripts/golden_paths.py check-junit`がJUnit XMLを読み、選んだ経路の試験がskipされたか結果が無ければ失敗する。
    全件の実行（master・develop・release・統合候補・PR・初回push・判定できない入力）でも、JUnitに現れた経路の試験のskipを失敗にする。
  - 指定の実在・持ち主のglobの鮮度・持ち主の一意性・形式検証スキルの実在は`golden_paths_invariant_test.py`が確かめる。
- 全件実行の条件（`scripts/ci_scope.py`）は変えていない。
  抑制コメントやskipの追加そのものを遮断する検査は置かない（[過剰設計の抑制](concepts-overengineering.md)）。
  経路の試験が実行されたかの確認は、検査が働いたことの確認として置いた。

## 機械で確かめない決まり

- 台帳に載せる経路の選択（ユーザーへの影響と継続費用で選ぶ）は判断であり、検査にしない。
  載せる・外す時は本書「外した流れ」を更新する。
- process-loopの統括（LLM）の判断（選定、並行数、公開の時機、/interveneで伝える内容）は試験の対象にしない。
  コードは統括の判断を置き換えない（[process-loopの設計コンセプト](concepts-process-loop.md)）。
  経路の試験は、監督・CLI・レーン・リースなどコードの契約に置く。

## process-loop周りの3時点比較

観測日は2026年12月6日。
`git rev-list -1 --before=<日時> origin/develop`で時点を特定し、git show・log・ls-tree・grepで観測した（コードは実行していない）。

| 時点 | 完全OID | 形 |
| --- | --- | --- |
| 約4週間前（`--before=2026-11-08T23:59:59+09:00`） | `235f4372ecd84914700bbd0b890760ba00192033` | 機械の常駐ループ（`_atk/wi/process_loop*.py`の15モジュール）が統括会話を起動し、origin単位の処理所有、無進捗の再起動抑止、作業ツリーの隔離、完了検収、自己更新を持つ。統括のAskUserQuestionはhookで拒否 |
| 約2週間前（`--before=2026-11-22T23:59:59+09:00`） | `f9ad25d7b4f153d79be67d6fd4c3b70a77904a71` | ランチャーは対話CLIの起動と再起動（連続3回の異常で終了）だけで、判断は全て統括（`atk-mode/playbooks/process-loop.md`） |
| 現在（作業ブランチの基点のmerge-base） | `b7c2942534aa89c90852fac2349e26ae71dec345` | 監督（`_atk/loop/`）がagents_server上の統括を起こし、交代させる。担当・レーン・リースの所有は監督の会話ID |

### 失われた・変わった振る舞いと保証

| commit | 失われた・変わったもの |
| --- | --- |
| `e7e39665e`（11-11） | 統括のAskUserQuestionを拒否するhookを撤去し、統括が質問できる状態へ戻した |
| `dfe757772`（11-22） | 33ファイル（試験19本）を削除。処理所有、無進捗の再起動抑止、worktreeの隔離と上流同期、完了検収、自己更新・mise更新、開始前の活動猶予、Stopの自律終了hook |
| `1a475c2d1`・`bb846de4f`（12-05） | 公開をrelease branchの定時便へ移し、統合の判定を統合候補のCI全体にした（`lane_publication.py`、`lane verify-project`を撤去） |
| `73ad229c0`（12-05） | 対話CLIの統括を撤去して常駐スケジューラーへ。交代と終了の保証（`process_loop_exit_gate.py`）と試験25本を削除 |
| `f4603a648`・`e99add79b`（12-06） | 画面からの対話を/interveneへ移し、旧記録との互換を消した |
| `34c4e6dc9`（12-06） | 状態機械、`lane-machine-interleavings`（レーンの相の全順序検査）、公開検収の試験（`publication_checks_test.py`）を含む48件（試験24本）を削除。選定・並行数・検収・公開の時機は統括の判断になった |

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
現行の監督（`34c4e6dc9`以後）への修正は6件だった。

### 経路と守りへの反映

- 現行の監督は`supervisor.py`の状態遷移だけが試験を持ち、`runner.py`・`launches.py`・`sessions.py`と、成功するhandoff・exec・リリース便の締切の伝言は試験が無かった。
  `process_loop_paths_test.py`を置き、`atk wi process-loop`の公開コマンドから監督の実際のループを通す（外部のagents_serverと`atk agents wait`の子だけを偽物にする）。
  経路は`process-loop-supervisor`と`process-loop-orchestration`。
- 統括が読むスキルは作り直しのたびに書き直され（修正25件）、指示するコマンドと実装の食い違いを捕まえる守りが無かった。
  `process-loop-orchestrator-instructions`として、委譲プロンプトとスキルが指す`atk`のサブコマンドとオプションの実在を確かめる。
- レーンの統合と回収は修正が最も多く、`lane-machine-interleavings`の撤去で全順序の検査を失った。
  `process-loop-lanes`は公開入口から通す既存の試験を結び付けた。
- 選定とリース（`process-loop-selection`）は`process_flow_e2e_test.py`の通しとリースの競合の試験を結び付けた。
- 統括が質問で止まらないこと（予備調査の候補G）は、`e7e39665e`で質問できる状態へ戻した意図的な変更であり、台帳に載せない。

## 形式検証の判定

- process-loop-supervisor: 形式検証の判定: 当てない（`run.lock`で監督は1つで、起動し直しも状態をファイルだけに持つ。経路の試験で届く）
- process-loop-orchestration: 形式検証の判定: 当てない（書き手は監督1つで、配送の少なくとも1回とkill時点ごとの再送は`supervisor_test.py`のクラッシュ点の試験が網羅する）
- process-loop-orchestrator-instructions・process-loop-screen・hook-delivery・update-dotfiles: 形式検証の判定: 当てない（並行する更新や状態遷移を持たないか、逐次の処理である）
- process-loop-selection・wi-submit-sync: 形式検証の判定: 当てる（リースとWIの同期の競合）。
  既存の`git-sync-interleavings`・`operation-approval-interleavings`を台帳から指す
- agents-delegation: 形式検証の判定: 当てる（委譲の受領と管理サービスの世代交代の競合）。
  既存の`rotation-receipt-interleavings`・`forward-reconnect-interleavings`・`service-update-interleavings`を台帳から指す
- process-loop-lanes: 形式検証の判定: 当てる（並行する統合と回収で作業を失う害が大きく、修正が最も集中し、試験は順序の一部しか届かない）。
  検証は未作成で、本作業の範囲では未達とした

## 外した流れ

- update-dotfilesのランチャーからchezmoi・post-applyまでを1本で通す確認は、pytestではなくCIのstep（`scripts/check_update_dotfiles_upgrade.py`）が持つ。
  台帳の経路の試験はランチャー・本体・post-applyの公開入口ごとの試験にした。
- 統括画面の実描画の試験（`browser`の印）は通常のpytestで動かないため、経路の試験はAPIの試験にした。
- 統括の判断（選定、並行数、公開の時機、/intervene）は上記の理由で載せない。

## 経路を壊す変更での確認とCIの所要

（CIでの確認の後に追記する）

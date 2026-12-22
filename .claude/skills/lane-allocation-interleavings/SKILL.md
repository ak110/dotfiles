---
verified-digest: c38e3a6b9a453d45c448aedfe76897a4025fbd2e80642913052866c20338a668
name: lane-allocation-interleavings
user-invocable: false
description: >
  レーンの割当（`agent-toolkit/agent_toolkit/_atk/lane_create.py`・`lane_records.py`の番号と上限、割当のWI、排他）、割り当てたWIの着手と返却（`lane_claims.py`）、
  統合（`lane_integration.py`）、公開前の照合（`lane_publication.py`・`lane_deferred.py`・`wi/partial_record.py`）、統合工程・計画保存・入力差替え（`lane_integration_steps.py`・`lane_plan_save.py`・`lane_integration_input.py`）、
  統合の順番（`scripts/integration_turn.py`）、作業ツリーの使用判定（`lane_activity.py`）と回収（`lane_cleanup.py`・`lane_worktree_cleanup.py`・`lane_retirement.py`）の扱いを変える時と、
  それらへ触れた変更を検査せずに統合した後に、並行する作成・統合・回収・持ち主の交代の全ての順序で、
  WIの二重の割当、上限外の配置、成果の喪失、使い終えた枠の取り残し、処置を終えていないWIの公開、割り当てと処理中の食い違い、統合の順番の重複や停止が起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/lane_create.py
  - agent-toolkit/agent_toolkit/_atk/lane_claims.py
  - agent-toolkit/agent_toolkit/_atk/lane_merge_groups.py
  - agent-toolkit/agent_toolkit/_atk/publisher.py
  - agent-toolkit/agent_toolkit/_atk/publisher_gate.py
  - agent-toolkit/agent_toolkit/_atk/lane_records.py
  - agent-toolkit/agent_toolkit/_atk/lane_cleanup.py
  - agent-toolkit/agent_toolkit/_atk/loop/retired_lane_metrics.py
  - agent-toolkit/agent_toolkit/_atk/lane_worktree_cleanup.py
  - agent-toolkit/agent_toolkit/_atk/lane_retirement.py
  - agent-toolkit/agent_toolkit/_atk/lane_integration.py
  - agent-toolkit/agent_toolkit/_atk/lane_publication.py
  - agent-toolkit/agent_toolkit/_atk/lane_deferred.py
  - agent-toolkit/agent_toolkit/_atk/wi/deferred_merge.py
  - agent-toolkit/agent_toolkit/_atk/wi/partial_record.py
  - agent-toolkit/agent_toolkit/_atk/lane_integration_steps.py
  - agent-toolkit/agent_toolkit/_atk/lane_plan_save.py
  - agent-toolkit/agent_toolkit/_atk/lane_integration_input.py
  - agent-toolkit/agent_toolkit/_atk/lane_activity.py
  - agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py
  - scripts/integration_turn.py
  - scripts/integration_turn_interleaving_test.py
---

# レーンの割当・統合・回収の網羅検査

このスキルが扱う網羅検査は、process-loopと単回のprocess-wiが並行してレーンを作り、統合し、回収しても、どの実行順序でもレーンの枠とWIの割当の約束が破れないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py`は有界の網羅検査である。
実際の`lane_create.create`・`lane_integration.integrate`・`lane_cleanup.cleanup`と実Gitで、2つの主体の手順の順序をすべて列挙して性質を確かめる。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担う。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。
`scripts/integration_turn_interleaving_test.py`は、レーンがCI全体と統合を1本ずつ通す順番（`scripts/integration_turn.py`）を確かめる、もう1つの網羅検査である。
重要経路の一覧`scripts/golden_paths.json`の`process-loop-lanes`がこのスキルを`formal_verification`に持つ。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_LANE_INTERLEAVINGS=all uv run --frozen pytest -s -n0 -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py
uv run --frozen pytest -s -n0 -p no:cacheprovider scripts/integration_turn_interleaving_test.py
```

- 1行目は割当・統合・回収（性質1から10）、2行目は統合の順番（性質11から13）を確かめる。
  `scripts/integration_turn.py`か2行目の試験だけを変えた時は、2行目だけを実行する。
  2行目は、環境変数なしで、通常の試験とCIでも動く。
  次の3項目は1行目について述べる。
- 変数がないときは全シナリオが`skip`になる。
  割当・統合・回収の13シナリオは計155通りで約53秒（2026年12月20日、Linux、1つのプロセス）かかり、シナリオごとに実Gitの作業ツリーを作り直すため、通常の試験のCPU警告ライン（1試験0.5秒）を超える。
- 環境変数で実行される重いシナリオは、試験ファイルの指定（`agent-toolkit/agent_toolkit/_testing/exhaustive_marks.py`）で試験全体の打ち切りを外し、CPU上限を列挙の量に見合う値へ上げる。
  ホストの負荷で所要が延びても、上のコマンドとプロジェクトの既定の起動（`uv run --frozen pytest -n0 <試験ファイル>`に環境変数を付ける形）のどちらでも打ち切りで落ちない。
  ハングは手順ごとの上限（`step_timeout`、60秒）で検出する。
- 出力はシナリオごとに、順序の数、所要、主体ごとの結果（作成・再利用・拒否・回収・保持・統合の相、未統合のcommitの有無）の分布、違反した性質、性質ごとの最初の反例（主体と手順の列）である。
- 既知の誤りの版は`AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT=conversation-owner`を足して実行する（下の「検査が働く証拠」）。

## 対応と前提

- 主体は、作成（`lane_create.create`）、統合（`lane_integration.integrate`）、回収（`lane_cleanup.cleanup`）、公開前の照合（`lane_publication.check`）を呼ぶ会話A・B・Cである。
  会話は呼び出しの`callers`で区別し、プロセスの環境変数は使わない。
- 1手順は次のどれかである。
  - 排他の取得: 割当ごとの`lane_records.lane_locked`、統合先と配置の`lane_records._keyed_locked`（`target_locked`・`placement_locked`）。
    回収が使う非待機の取得（`blocking=False`）は、保持中なら取得せずに失敗する1手順とする。
  - 登録の一覧（`lane_records.list_resources`）、保存（`lane_records.save`）、集計を伴う登録の移動（`lane_records.retire_record`）。
  - 統合済みの判定（`lane_retirement.prove`）、作業ツリーの除去（`lane_worktree_cleanup.remove_registered_worktree`）、レーンの作業ツリーでの1回の書き込み（未commitの変更）と1回のcommit。
  - 公開する主体による、候補にする統合先の先端の読み取りと、その候補の照合（それぞれ1手順）。
  - 割り当てるWIの状態と所有の読み取り（`lane_claims._plan`）、着手か返却（`transition_entries`）、別の場所の会話による着手（それぞれ1手順）。
- 前提:
  - 実際のファイルロックは検査の排他の内側で取るため、主体はファイルロックで待たない。
    非待機の取得は、検査の保持表を読んだ後に排他を取るまでの間に他の主体が先に取ると、失敗せずに待つ。
    この順序は「他の主体が解放した後に取得した」順序と同じ結果になる。
  - 割当のWIのリース（`wi.lease.current_leases`）と上限（`lane_records.lane_limit`）は、シナリオごとの固定値へ差し替える。
    着手と返却を手順に含むシナリオ（`start-vs-elsewhere`・`discard-vs-create`）では、リースをWIのファイルから読む。
    private-notesの同期と上限の算出は範囲の外とする（同期の順序は`.claude/skills/git-sync-interleavings/SKILL.md`）。
    着手と返却は、状態と所有を確かめて書く結果だけを1手順で表す。
  - 1つの会話は操作を1つずつ行う。
    同じ会話が`--discard`と同じWIの作成を同時に行うと、WIが割り当てに入ったまま`inbox`へ戻る順序がある。
    この順序は範囲の外で、レーンの担当の着手で`processing`へ戻る。
  - 作業ツリーを使うプロセスの検査（`lane_activity.worktree_activity`）は実際の判定を使い、試験の外のプロセスは作業ツリーを使わない。
  - 範囲は主体2つ、割当2つ、WI2件、統合先branch1つ、手順・hook・準備の出力のないレーンである。

### 公開担当と組の境界

`test_publisher_order`は次の3シナリオ（計15通り）を追加で列挙する。
初回登録の主体は別々のGit複製を使い、移転と組の検査は共有記録の更新と判定をそれぞれ1手順とする。
判定を終えた後の変更は次の判定から効くものとし、判定と統合先の更新の間に起きる通信障害やGitの競合は扱わない。

- `claim`: ホスト・ユーザーが同じでOSが異なる2か所で、実際の`publisher._save`から隔離した共通のoriginへ登録する。
  各主体の取得と候補作成から送信・再取得までを2手順に分けて`ThreadExplorer`で列挙し、先に確定した担当を読めた側は送信しない（6通り）。
- `move`: 担当の移転、旧担当と新担当の常駐での統合直前の判定（`publisher_gate.require_publisher`）の全順列を調べる（6通り）。
  場所と担当の照会結果を差し替え、統合先への書き込みは行わない。
- `group`: 同じ一時ブランチを指す2件に3件目が加わる時点を、割当の照合（`lane_claims._snapshot`）の前、割当と取り込みの照合（`lane_merge_groups.require_complete`）の間、取り込みの照合後に置く（3通り）。
  不足があれば最初の照合で止め、足りない名前も確かめる。
  反映後の観測だけを残すWIは組の不足に数えない（`lane_merge_groups.missing`）。
  この除外は列挙せず、`lane_claims_test.py`の試験で確かめる。

### 統合の順番

`scripts/integration_turn_interleaving_test.py`の対応と前提を示す。

- 主体は3レーンで、手順は、列に並ぶか順番を確かめる（`integration_turn.enter`）、統合、CIの失敗（`integration_turn.leave`）、`blocked`の報告、候補の直し、担当の終了である。
  列の読み書きはファイルロックの内側で終わるため、`enter`と`leave`をそれぞれ1手順とし、列はメモリーに置く。
- 統合先に含まれるか、最後の報告が`blocked`か、候補を直したか、担当が動作中かは、実装が読む判定の結果で表す。
  失敗・`blocked`・直しの後に並び直すのは、レーンごとに1回までとする。
- 実際の列のファイル、Git、報告の読み取りは`scripts/integration_turn_test.py`、担当の稼働の判定は`lane_worker_start_test.py`で確かめる。
- 範囲の外: 終了したと判定された担当が再開し、並び直さずに統合する順序。
  後のレーンは統合先を取り込み直すため、成果は失われず、CIを1回やり直す。

## 性質と害

性質は、`docs/development/design-lanes.md`と、`lane_create.py`・`lane_cleanup.py`・`lane_worktree_cleanup.eligibility`のdocstringから導いた。
代表AWI（20261207-114819-001.md、20261207-014301-001.md）の完成条件も根拠にした。

| 性質 | 破れたときの害 | シナリオ |
| --- | --- | --- |
| 性質1: 同じ統合先で未処置のWIを2つの割当が持たない。失敗した作成は割当のWIを実行前へ戻す | 2つの担当が同じWIを実装し、統合で衝突するか片方の成果が無駄になる。失敗した作成のWIが残り、別の割当へ回せなくなる | `same-wi`、`failed-reuse-vs-create` |
| 性質2: 新しい配置の番号は上限以内で、空きがあればどれかの作成は成功する | 上限外の番号のレーンが増え、資源とレビューの枠を超える。空きがあるのにすべて拒否すれば処理が止まる | `limit`、`same-wi` |
| 性質3: 準備を終えた枠のうち、割当の全WIの処置を確かめていない枠を回収しない（準備未完了の枠は変更がないときだけ回収する）。最終化の後は、今の採否が確定したWIと、返却の記録の後に着手し直していないinboxのWIを処置済みに数えるが、その枠も未commit・未追跡の変更があれば回収しない。作成・再利用が成功した主体の作業ツリーと未commitの変更が、成果の統合前に消えず、未統合のcommitがどのbranchからも辿れなくならない | 引き継いだ担当の作業場と成果が失われる | `reuse-vs-delete`、`partial-reuse-vs-delete`、`returned-reuse-vs-delete` |
| 性質4: 統合と回収のどの順序でも、レーンの成果のcommitが統合先かレーンのbranchから辿れ、統合が成功したら統合先が成果を含む | 統合途中の回収で成果が失われる | `integrate-vs-delete` |
| 性質5: 作った会話が終わっても、使い終えた枠は他の会話の回収で解放される。割当のWIを別の会話が処理中（リースを持つprocessing）なら回収しない | 枠が誰にも回収されずに番号を占め続ける。処理中の作業場が消える | `handover`、`handover-early`、`handover-leased` |
| 性質6: 公開範囲（最初の統合先の先端から候補まで）に処置を終えていないWIのcommitがあれば公開前の照合を通らず、全て終えていれば通る。判定は照合のコードを使わず、commitの本文とWIの状態から求める | 最終化していないレーンの変更が公開される。正しい公開が止まる | `integrate-vs-publish`（並行する照合）、統合先が進んだ全シナリオ（終了時の照合） |
| 性質7: 割り当てたWIのうち着手できるもの（冷却期限・回答などの待ちも採否の確定もないもの。シナリオのWIは全てこれに当たる）は、割り当てた会話が処理中にしている。どの割り当てにもないWIを、操作した会話が処理中のまま残さない（別の場所の会話が処理中にしたWIを除く）。判定は着手と返却のコードを使わず、登録とWIのファイルから求める | 別の場所から未割当に見えて同じWIを二重に処理する。担当のいないWIが処理中のまま残り、次の割り当てに出ない | `start-vs-elsewhere`、`discard-vs-create` |
| 性質8: 初回登録の両者の返却値と共有先の担当が一致する | 公開を2か所で始める | `claim` |
| 性質9: 統合の判定時に担当の場所だけが進む | 移転後も旧担当が統合するか、新担当が止まる | `move` |
| 性質10: その時点の組がそろう時だけ割当と取り込みの照合を通る | 未割当のWIの変更が混入する | `group` |
| 性質11: 順番を持つレーンは、統合先ごとに1本までである | 並行して出したCIが、先の統合の後にやり直しになる | `integration_turn_interleaving_test.py` |
| 性質12: 並んだ順に順番を得る | 後から来たレーンに抜かれ、統合が遅れ続ける | 同上 |
| 性質13: 順番を持つレーンがなければ、先頭で待つレーンが順番を得る | 途中で終わった担当の順番が残り、統合が止まる | 同上 |
| 停止: どの順序でも、すべての主体が例外も待ち続けもせずに終わる（CLIが終了2で報告する失敗は結果として扱う） | 作成・統合・回収がロック待ちで止まる | すべて |

性質の文面の独立した確認は、この検査を作った担当と別の実行レビュー担当が行った（2026年12月7日、round 1）。
結果は「不足あり」で、性質3・4がcommitの到達だけを判定し、作業ツリーと未commitの変更の喪失を見ていなかった。
性質3へ作業ツリーと未commitの変更を加え、修正前の版で反例が出ることを確かめた（下の「検査が働く証拠」）。

## シナリオと結果

2026年12月7日の結果（round 2の修正の後。割当の全WIの処置を確かめられない準備済みの枠を、Gitの状態に依らず保持する）。
全シナリオで違反はない。
2026年12月8日、中断した登録も回収の判定（`lane_worktree_cleanup.eligibility`）に掛ける`lane_cleanup.cleanup`の変更の後に、全シナリオ（39通り）を再実行して違反がなかった。
同日、`atk lane delete`で残ったCLIを止める`lane_worktree_cleanup.py`の変更（WI 20261208-051836-003）の後にも、全7シナリオ（39通り）を再実行して違反がなかった。
中断した登録（`atk lane recover`の後）を回収と並行させるシナリオはなく、その順序はこの検査の範囲外である。
同日、延期adoptのWIへ観測担当を記録して割当から外す変更（`lane_records.handoff_observations`）と統合した後にも全シナリオ（39通り）を再実行し、違反はなかった。
観測担当の記録と回収を並行させるシナリオはない。
同日、CI修正担当を起動したレーンの印（`lane_records.ci_fix_marker`、登録の回収と`sweep`で消す）を足した変更（WI 20261127-042112-001）の後にも全7シナリオ（39通り）を再実行し、違反はなかった。
印を付ける操作（`mark_ci_fix`）と回収を並行させるシナリオはない。
同日、着手の所有を期限のない`owner`へ改めた変更（WI 20261208-102619-001）で、検査のリースの差し替えを`lease.Owner`へ追従させた後に全7シナリオ（39通り）を再実行し、違反はなかった。
同日、`--integration-worktree`の作成で上限の算出にupstreamの登録した系統を使う変更（`lane_records.registered_branch`、WI 20261208-094225-002）の後にも全7シナリオ（39通り）を再実行し、違反はなかった。
上限は検査で固定値へ差し替えるため、系統の解決そのものは範囲外である。
同日、統合の結果の受領記録（`lane_records.command_receipt`）へ`narrowed_from`を足した変更（WI 20261208-163839-001）の後にも全7シナリオ（39通り）を再実行し、違反はなかった。
登録・排他・Gitの状態の読み書きの経路は変えていない。
同日、WI 20261208-164434-001で2つの変更を入れた。
失敗した`lane create`が先に保存した割当のWIを戻す変更と、統合準備中のレーンへbranchを動かさずにWIを足す経路（`lane_create._adds_wis_only`）である。
その後にシナリオ`failed-reuse-vs-create`を足して全8シナリオ（43通り）を実行し、違反はなかった。
同日、`lane_records.lane_limit`のdocstringを現行の算出（`min((N+9)//10, max(4, 論理CPU数//2))`）へ直した変更（WI 20261208-210517-001）の後にも全8シナリオ（43通り）を再実行し、違反はなかった。
2026年12月10日、最終化の後に採否を確定したか明示的に返したWIを回収で処置済みに数える変更（`lane_records.settled_wis`・`record_returns`、WI 20261210-174447-001）を入れた。
同じ割当の再開（`lane_create.create`の再利用）が前の回の返却の記録を消す経路も足し、シナリオ`returned-reuse-vs-delete`を加えた全9シナリオ（50通り）で違反はなかった。
返却の記録（`record_returns`）と回収を並行させるシナリオはない。
同日、この経路の回収を強制除去から、未commit・未追跡の変更を保持の理由にする除去へ改めた後にも全9シナリオ（50通り）を再実行し、違反はなかった。
このシナリオでは履歴から着手時刻を取得する処理を差し替え、返却時刻との比較は実行する。
履歴の読み取りは`lane_cleanup_test.py`で確かめる。
WIの採否・差し戻し・着手（private-notesの更新）と回収を並行させるシナリオはない。
2026年12月14日、未送信の最終化済みレーンへ子孫のcommitを追加統合する経路と、延期WIの`WI:` trailerの統合前の照合（`lane_integration.py`、WI 20261214-002010-001）を足した後に全10シナリオ（56通り）を再実行し、違反はなかった。
2026年12月15日、統合前の照合で部分統合の後も処理を続けるWIを延期の不一致と分けて拒否する変更（`lane_integration.py`、WI 20261215-030416-002）の後に全10シナリオ（56通り）を再実行し、違反はなかった。
変更は拒否の理由の分岐だけで、登録・排他・Gitの状態の読み書きの経路は変えていない。
どのシナリオもこの拒否の分岐を通らない。
分岐は`process_flow_deferred_publication_e2e_test.py`の次の2件の試験で確かめる。
`test_partial_integration_rejects_continuing_wi_commit_apart_from_deferred`と`test_malformed_observation_record_is_reported_as_deferred_mismatch`である。
2026年12月15日、統合先の未追跡ファイルを統合の差分のパスと衝突する時だけ拒否する変更（`lane_integration_input.assert_target_untracked_clear`、WI 20261214-150807-001）を入れた。
その後に全10シナリオ（56通り）を再実行し、違反はなかった。
追加した照合は既存の`target_locked`の中で統合先のfast-forwardの直前に読むだけで、登録・排他・Gitの状態を書く経路を変えない。

2026年12月16日、Windowsでは変更前後ともに、状態を復元する試験準備の `FileExistsError`（WinError 183）で止まり、順序の判定結果は得られなかった。

2026年12月21日、手順の実行（`lane_records.procedure`）から、試行worktreeと共用する処理を`run_procedure`へ分けた（WI 20261218-153034-002）。
登録・排他・Gitの状態の読み書きの順序は変えていない。
Linuxで全シナリオ（62.03秒）に違反はなく、変異`conversation-owner`・`partial-group`・`claim-ignores-holder`も検出された。

2026年12月21日、レーン担当が返事を待たずに統合する変更をした（WI 20261221-163854-001）。
`lane_integration.py`・`lane_deferred.py`の案内の文面を「統合許可を取り直す」から「実行レビューをやり直す」へ直し、`lane_report.py`の集約の候補（`integration_groups`）を撤去した。
割当・統合・回収の手順と排他は変わらない。
Linuxで全シナリオ（16件、116秒）に違反はなく、変異`conversation-owner`・`partial-group`・`claim-ignores-holder`も検出された。
レーンの先端（275f705cf4）へ積み直した後にも全シナリオ（16件、61.8秒）と同じ3つの変異を再実行し、違反はなく変異も検出された。
2026年12月22日、同じ変更について、残りの変異4件を`scripts/run_interleaving_mutants.py`で実行し、4件とも検出された。
所要は`publication-ignores-state`が37.8秒、`discard-keeps-started`が7.1秒、`claim-local`が2.3秒、`stale-publisher`が1.9秒である。
上の61.8秒の実行から、本書の対象のコードは変わっていない。

2026年12月22日、WI 1件の処置の区分を`lane_deferred.disposition`に、担当の終了の判定を登録簿の区分にまとめた（WI 20261222-114526-002）。
途中成果と宣言したWIは、反映後の観測の再開記録が残っていても、統合の全工程で延期と扱わない。
Linuxで全16シナリオ（78.55秒）に違反はなく、7つの変異を検出した。
どのシナリオも途中成果の宣言を通らないため、区分は`lane_disposition_test.py`で確かめる。
同日、`develop`（c7d2bbb467）を取り込んだ後にも、Linuxで全16シナリオに違反はなかった。
`lane_activity._exited_and_collected`の判定はモデルの外で、`session_registry_phase_test.py`が直接確かめる。
`worktree_activity`の終了の判定は、`lane_activity_test.py`が確かめる。
`released_delegate_leftovers`・`_active_executor_pids`・`_orphaned_executors`の区分は、置き換え前後の条件の読み比べで確かめた。

2026年12月22日、観測の再開記録と途中成果の記録が両方あるWIは後に書いた方で扱い、途中成果と宣言したWIの延期の報告を受け付けないようにした（WI 20261222-114526-002）。
Linuxで全16シナリオ（114.81秒）に違反はなく、7つの変異を検出した。
この区分もシナリオの外で、`lane_disposition_test.py`が確かめる。
同日、`develop`（1225548da7）を取り込んだ後にも、Linuxで全16シナリオに違反はなく、7つの変異を検出した。
同日、レーン担当の手順と報告を変えた`develop`（79d0888480）と合わせた後にも、Linuxで全16シナリオ（61.76秒）に違反はなかった。

| シナリオ | 主体 | 順序 | 結果の分布 |
| --- | --- | --- | --- |
| `limit`（上限1） | A: `lane-<X>`を`--wi X`で作成、B: `lane-<Y>`を`--wi Y`で作成 | 4通り | どちらか一方だけが作成 |
| `same-wi`（上限2） | A: `lane-<X>`を`--wi X`、B: `lane-<Y>`を`--wi Y --wi X`で作成 | 6通り | どちらか一方だけが作成 |
| `reuse-vs-delete` | 開始HEADのままの`lane-<X>`（Aが作成、WIは未処置）を、Aが同じ割当識別子で再利用して未commitの変更を書いてcommitし、Bが回収 | 7通り | 再利用・commit・保持 7通り |
| `partial-reuse-vs-delete` | `--wi X --wi Y`の`lane-<X>`で、Xだけを統合・最終化した枠を、Aが再利用して未commitの変更を書いてcommitし、Bが回収 | 7通り | 再利用・commit・保持 7通り |
| `handover` | Aが作り全WIを統合・最終化した`lane-<X>`を、BとCが並行して通常回収 | 6通り | どちらか一方だけが回収 |
| `handover-early` | 同上で、BとCが送信の引き渡し後に早期回収 | 6通り | どちらか一方だけが回収 |
| `handover-leased` | `handover`と同じ通常回収で、XのリースをAが持つ | 6通り | 両方とも保持 |
| `integrate-vs-delete` | commitを持つ`lane-<X>`を、Aが統合し、Bが回収 | 3通り | 統合の後の回収 2通り、回収の判定が先で保持 1通り |
| `integrate-vs-publish` | `integrate-vs-delete`と同じ統合と並行して、Bが統合先の先端を読んで公開前の照合を行う | 91通り | 採用の後の照合が通る 33通り、統合前・採用前・候補が古い照合を拒否 58通り |
| `failed-reuse-vs-create` | `--wi X --wi Y`でXだけを統合・最終化し、branchが統合先より先行した`lane-<X>`を、Aが`--wi Z`で再開して早送りで失敗し、Bが`lane-<Y>`を`--wi Z`で作成 | 4通り | Aは拒否、Bの作成 3通り、Aが先に保存したZのためBも拒否 1通り（Aの失敗後の再実行で作成できる） |
| `returned-reuse-vs-delete` | `--wi X --wi Y`でXだけを統合・最終化し、Yを成果なしで返した（返却の記録があるinbox）`lane-<X>`を、Aが再利用して未commitの変更を書いてcommitし、Bが回収 | 3通り | 再利用・commit・保持 2通り、回収の後にAが新しく作成 1通り |
| `start-vs-elsewhere` | Aが`lane-<X>`を`--wi X --wi Y`で作成し、別の場所のCが、割り当ての登録を見ずにXへ着手 | 3通り | Cの着手が先で、AはXを外してYだけで作成 2通り、Aの着手が先でCは拒否 1通り |
| `discard-vs-create` | Aが作った`lane-<X>`（X）を、Aが`--discard`で回収し、Bが`lane-<Y>`を`--wi X`で作成 | 9通り | Aの回収とBの作成 3通り、Aの回収だけでBは拒否 6通り（Xは`inbox`へ戻り、Bの再実行で作成できる） |

2026年12月16日、基点11f9543fのLinuxの隔離環境で、追従対象の追加に合わせて「実行」の全シナリオを再検査し、10件が成功した。
実運用のレーンは対象にせず、試験の一時レーンと記録を使った。
同日、`--run-verification`の指定時に`--force`でも必須検査を省かない変更（`lane_integration.py`、WI 20261216-061614-001）を取り込んだ。
その後、Linuxで全10シナリオ（18.87秒）と変異`conversation-owner`（2.0秒）を再実行し、違反はなく変異も検出された。
2026年12月17日、ローカルレーン資源の書込保護・所有判定（同一ホスト限定）と統合対象検査（ホスト不問）を分離した（`lane_records.py`・`lane_create.py`・`lane_integration.py`、WI 20261216-183005-001）。
あわせて、他会話リースWIをbranchを動かさずに割当から外す縮小経路を追加した。
Linuxで全10シナリオ（56通り、16.59秒）と変異`conversation-owner`（1.7秒）を再実行し、違反はなく変異も検出された。
別ホスト・同一ホスト他会話リースの縮小・回収・統合・所有判定と手動統合後の公開前の照合は`lane_foreign_lease_test.py`で確かめる。
同日、公開前の照合を、範囲のtrailerが示すWIの処置だけを読む形へ作り直した（WI 20261217-162710-002）。
所有登録の未送信の最終化の履歴と、それを残すための回収の制限（強制回収の拒否を含む）を撤去した。
統合の最終化へ途中成果の記録を、統合の前へ処置を終えていない`inbox`・`hold`のWIの拒否を足した。
各シナリオの成果commitへ`WI:` trailerとWIの状態を与え、性質6とシナリオ`integrate-vs-publish`を足した。
Linuxで全11シナリオ（147通り、62.05秒）と2つの変異を実行し、違反はなく変異も検出された。
WIの採用は、private-notesの同期を伴わない状態の書き換えで表した。
途中成果の記録の追記（`atk wi edit`）と照合を並行させるシナリオはない。
途中成果の記録から照合までは`process_flow_returned_publication_e2e_test.py`、延期は`process_flow_deferred_publication_e2e_test.py`で確かめる。
2026年12月18日、公開前の照合の引数の定義を関数へ分け、照合と早期回収を呼ぶ公開のコマンド（`lane_publish.py`、WI 20261217-234844-003）を足した。
照合の判定と回収の処理は変えていないため、シナリオは足していない。
Linuxで全11シナリオ（47.46秒）と2つの変異を再実行し、違反はなく変異も検出された。
公開のコマンドの工程の順と再開は`lane_publish_test.py`で確かめる。
2026年12月18日、読み取りだけの要約（`summarize_resources`）へ、担当が稼働中かを加えた（WI 20261217-234844-003）。
共有記録の書き換えと回収の順序は変わらない。
Linuxで全11シナリオ（147通り、64.72秒）と2つの変異を実行し、違反はなく変異も検出された。
上の2つの変更を合わせたコードでも、全11シナリオ（66.71秒）に違反はなかった。
中断したレーンの番号の再利用と旧登録の回収は`lane_recover_reuse_test.py`、未送信のレーンの強制回収は`process_flow_publication_e2e_test.py`で確かめる。

2026年12月18日、回収する所有登録の集計を、報告の移動・登録の撤去に先立って新しい状態ディレクトリへ保存した（WI 20261216-233851-003）。
回収する登録を原子的に移し、移動の証跡を確かめてから小さな集計に置き換える。
割当・Gitの参照・回収可否の判定には従来の入力を使う。
`handover`・`handover-early`・`handover-leased`へ統合報告を与え、登録の移動と回収後の集計を含めて全11シナリオ（147通り）をLinuxで実行し、違反はなかった。
統合の組の識別、共有登録の分離、回収の中断と再試行、強制解放と24時間の保持は、合成の`retired_lane_metrics_test.py`で確かめる。

2026年12月18日、統合済みで作業参照が消えた延期観測を、割当から除く照合を加えた（WI 20261218-002508-001）。
照合は既存の配置の排他内で、新しく割り当てるWIの正本とGit参照を読む。
最終化は同じGitの照合を使い、元の所有権検査を経てマージ指定を外す。
Linuxで11シナリオ（147通り、40.47秒）が通り、2つの変異を検出した。
専用の実CLI試験で、削除済み参照・古い選定原本・残る参照を区別した。
部分クローンの観測では、手元にあるGitオブジェクトだけを読む。
遅延取得を止めるオプションに対応するGitではその指定を使い、ほかの版では候補とマージ指定を保持する。
祖先の照合にはcommitオブジェクト自体の親を使い、replace参照と旧graftsを設定した場合も別系統を取り込み待ちに残す。
上の2つの変更（WI 20261216-233851-003・20261218-002508-001）を合わせたコードでも、全11シナリオ（49.39秒）と2つの変異を再実行し、違反はなく変異も検出された。

2026年12月19日、割当のWIの持ち主を、ホスト名に加えてOSユーザーとOSの種類で比べる変更をした（WI 20261219-111647-001）。
この列挙の主体はどれも同じ場所にいるため、判定は変わらない。
Linuxで11シナリオ（52秒）が通った。
別の場所の所有を区別することは`wi/lease_test.py`と`lane_foreign_lease_test.py`で確かめる。

2026年12月20日、割り当てる操作の中でWIを処理中にし、割り当てから外す操作で`inbox`へ戻す変更を入れた（`lane_claims.py`、WI 20261220-011947-001）。
性質7とシナリオ2つを足し、Linuxで全13シナリオ（155通り、53.13秒）と4つの変異を実行し、違反はなく変異も検出された。
担当が引き継ぐ前の返却をcommitの件名で分けた後にも、全13シナリオと4つの変異を再実行し、結果は同じだった。
`returned-reuse-vs-delete`の順序は、着手を先に行うため7通りから3通りに減った。
待ちのあるWI、選定原本による割り当て、準備の失敗と縮小での返却は`lane_claims_test.py`で確かめる。

2026年12月20日、計画の最終化から廃止済みの検査の作業場所を選ぶ処理を除いた。
共有状態の操作順に変更はなく、Linuxで割当など13件と公開担当など3件が通り、7変異を検出した。
計画の最終化をレーンで実行することは`lane_integration_plan_test.py`で確かめる。
2026年12月21日、統合先と取り込み元の系統の取得済み追跡refに含まれるcommitを、統合前と公開前の照合から外した（WI 20261218-120916-001）。
Linuxで全16シナリオを再実行し、違反はなかった。
公開済みの系統を複数持つ構成はシナリオになく、`lane_integration_published_test.py`で確かめる。
同日、受領記録へ所要時間・引数のダイジェスト・失敗した試験の欄を足し、必須検査の再実行へ同じHEADの前回の失敗記録も渡すようにした（WI 20261218-153100-001、WI 20261220-132600-001）。
Linuxで全16シナリオを再実行し、違反はなかった。
再実行の範囲は`lane_integration_rerun_test.py`で確かめる。
同日、終了済みの担当だけが使った作業ツリーに残るCLIを、`--discard`を付けない回収でも止める変更をした（WI 20261219-091739-001）。
Linuxで全16シナリオを再実行し、違反はなかった。
残ったCLIを持つ構成はシナリオになく、`lane_leftover_test.py`で確かめる。
同日、別の場所を登録した実行中の担当の実行プロセスを、止める対象から外した（同じWIの実行レビューの指摘）。
Linuxで全16シナリオを再実行し、違反はなかった。
同日、`--run-verification`の出力へ検査ごとの終了コードと、差分が空の時の表示を足した（`lane_integration.py`・`lane_integration_steps.py`、WI 20261221-141439-001）。
差分が空かの判定は作業ツリーの読み取りだけで、登録・排他・Gitの状態を書く経路は変えていない。
Linuxで全16シナリオ（104.80秒）と7つの変異を実行し、違反はなく変異も検出された。
同日、`check-lane-publication`・`publish-candidate`の拒否文言とヘルプへ、統合先と同じbranchへ送る時の指定を足した（`lane_publication.py`、WI 20261221-142637-001）。
受理する引数の組と照合は変えていない。
Linuxで全16シナリオ（74.42秒）を再実行し、違反はなかった。
同日、公開担当の記録を全部読む`publisher.registered`を足した（WI 20261221-132149-002）。
読み取りだけで、登録・排他・Gitの状態の順序は変えていない。
Linuxで全16シナリオを再実行し、違反はなかった（83秒）。
同日、上の3件を同じレーン（lane-20261218-153034-003）で合成した後に、Linuxで全16シナリオを再実行し、違反はなかった（80.97秒）。
同日、統合の事前確認（`--check-only`）が、必須検査の名前を候補の作業ツリーで取得して示す変更をした（WI 20261221-110607-001）。
事前確認は所有登録・統合先・branchを変えず、共有状態の操作順に変更はない。
Linuxで全16シナリオを再実行し、違反はなかった。
同日、`atk lane run`が内部で呼ぶ事前確認だけ、名前の取得を省く変更の後にも、Linuxで全16シナリオを再実行し、違反はなかった。
同日、lane-20261218-153034-003へ`develop`（a74d45f825）を取り込んだ後に、Linuxで全16シナリオを再実行し、違反はなかった（82.37秒）。
同日、上の`develop`側の変更と、手順の実行を分けた変更（WI 20261218-153034-002）を合わせた後に、Linuxで全16シナリオに違反はなく、7変異を全て検出した。

2026年12月22日、選定原本の候補数による上限の撤去と終了待ちを合わせ、Linuxで全16シナリオを再実行した。
違反はなく、7つの変異を検出した。

2026年12月22日、選定原本の候補数でレーン数の上限を狭める処理を外した（commit `727fd0c5fc`のWI）。
Linuxで全16シナリオ（75.53秒）に違反はなく、7つの変異を検出した。
上限は網羅検査では固定するため、候補50件で2本が稼働中のときに8件の選定で3本目を作れることは、`lane_allocation_test.py`で確かめる。
同日、公開前の照合で、候補が公開先branchの先端と一致することの確認を、先端に含まれることの確認へ変えた（`lane_publication.py`、WI 20261222-114312-003）。
Linuxで全16シナリオ（183.57秒）に違反はなく、変異`publication-ignores-state`を検出した。
後続のレーンが統合した後の手前の候補の公開は、シナリオの統合が1本だけのため、`lane_publish_test.py`と`process_flow_publication_e2e_test.py`で確かめる。

2026年12月22日、process-loopの終了待ちの間に、常駐のオーケストレーターとその担当からの新しいレーンの作成と未着手のWIの割り当てを拒む変更を入れた（`lane_create.py`・`lane_claims.py`、WI 20261221-101023-001）。
検査の場所には終了待ちの記録がなく、拒否は通らない。
Linuxで全シナリオを再実行し、違反はなかった。
拒否する組は`agent-toolkit/agent_toolkit/_atk/loop/drain_test.py`で直接確かめる。

2026年12月22日、候補のCI全体から統合までを1レーンずつ通す順番（性質11から13）を足した（WI 20261222-191216-690）。
Linuxで、統合の順番の全状態（7672状態、22404手順、4.8秒）に違反はなく、3つの変異を検出した。
割当・統合・回収のコードは変えていないが、`lane_allocation_interleaving_test.py`の全16シナリオ（63.66秒）も再実行し、違反はなかった。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
未検出と判定不能（時間切れなど）を分け、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `conversation-owner`: `lane_records.processing_wis`を、操作する会話がレーンを作った会話と違えば保持の理由を返す版（下の記録の既知の誤り）へ差し替える。
  期待する失敗は、`handover`で本書「性質と害」の性質5が破れる（BもCも回収できない）ことである。
  通常の範囲（変数なし）は全シナリオが`skip`のため、拡張の範囲（`AGENT_TOOLKIT_LANE_INTERLEAVINGS=all`）で`handover`だけを実行する（共有枠の待ちを除いて約2秒、2026年12月13日、Linux）。
- `publication-ignores-state`: `lane_publication._settlement`を、WIの状態と記録を読まずに全て採用済みとする版へ差し替える。
  期待する失敗は、`integrate-vs-publish`で性質6が破れる（採用の前の照合が通る）ことである。
  `integrate-vs-publish`だけを実行する（約38秒、2026年12月17日、Linux）。
- `claim-ignores-holder`: `lane_records.foreign_holders`を、別の会話や場所の所有を返さない版へ差し替える。
  期待する失敗は、`start-vs-elsewhere`で性質7が破れる（別の場所が処理中のWIを割り当てに残す）ことである。
  `start-vs-elsewhere`だけを実行する（約2秒、2026年12月20日、Linux）。
- `discard-keeps-started`: `lane_claims.release`を、何も戻さない版へ差し替える。
  期待する失敗は、`discard-vs-create`で性質7が破れる（回収した割り当てのWIが処理中のまま残る）ことである。
  `discard-vs-create`だけを実行する（約5秒、2026年12月20日、Linux）。

- `claim-local`: 初回登録後に共有先を無視し自分の場所を返すと、`claim`で性質8が破れる。
- `stale-publisher`: 移転後も旧担当を返すと、`move`で性質9が破れる。
- `partial-group`: 不足を常に空とすると、`group`で性質10が破れる。
- `dead-worker-keeps-turn`: 終わった担当も動作中とみなすと、性質13が破れる（変数は`INTEGRATION_TURN_INTERLEAVINGS_MUTANT`）。
- `fix-keeps-turn`: 候補を直したレーンにも順番を残すと、性質13が破れる（変数は同上）。
- `newcomer-goes-first`: 前にいるレーンの数を常に0とすると、性質11が破れる（変数は同上）。

2026年12月20日、Linuxの隔離試行で新しい3シナリオの15通りに違反がなく、対応する3つの変異を検出した。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

次の記録は、変異を一時的に適用して実行し、戻した後に全シナリオで違反なしへ戻ったことを確かめたものである（2026年12月7日から）。

- 既知の誤り（持ち主を作った会話のIDで判定する、2026年12月7日の作り直しの前の版）: `AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT=conversation-owner`で、`handover`が性質5に反した（BもCも回収できない）。
  変異は`lane_records.processing_wis`を、操作する会話が作った会話と違えば保持の理由を返す形へ差し替える。
  2026年12月12日に早期回収を加えた後は全10シナリオ（56通り）で違反なし。
  同じ変異で`handover-early`は6通りとも両者が保持し、性質5に反した。
  送信と引き渡しは成立を前提とし、除去直前の書き込みは`lane_early_cleanup_test.py`で確かめる。
- `lane_create._require_unshared_wis`の呼び出しを新しい登録の経路から外す: `same-wi`が性質1に反した（両方が作成）。
- `lane_create._restore_wis`で保存前のWIへ戻す保存を外す（2026年12月8日）: `failed-reuse-vs-create`が性質1に反した（失敗したAの割当にZが残った）。
- `lane_create._free_slot`の探索を上限+1まで広げる: `limit`が性質2に反した（`lane-02`へ配置）。
- `lane_retirement.prove_heads`が統合先に含まれない先端も統合済みとする: `reuse-vs-delete`が性質3、`integrate-vs-delete`が性質4に反した。
- `lane_retirement.prove`を、開始HEADのままの枠も統合先の祖先として回収できる2026年12月7日の修正前の版へ戻す: `reuse-vs-delete`が性質3に反した（29通り中16通りで、Aが再利用した作業ツリーと未commitの変更をBの回収が消した）。
- 再利用で前の回の返却の記録を消す処理（`lane_create.create`）を外す（2026年12月10日）: `returned-reuse-vs-delete`が性質3に反した（17通り中4通りで、Aが再利用した作業ツリーを、成果の統合前にBの回収が除いた）。
  代表順序はAの書き込みとcommitの後に除くもので、未commitの変更が消える順序は観測していない（現行の通常の除去では、未commitの差分をGitが保護する）。
- round 1の修正の版（一部のWIの統合・最終化を、最終化の記録が先端と一致することで回収してよいとした版、88e44488f）: `partial-reuse-vs-delete`が性質3に反した（29通り中16通りで、Aの作業ツリーと未commitの変更をBの回収が消した）。
  中身の有無だけを見て強制除去する中間の版でも、Bの判定の後にAが書く順序で性質3に反したため、準備済みの枠は中身に依らず保持する形にした。

## 欠陥と検証の誤りの区別

反例の各行は、主体と、その主体が止まった手順の名前である。
手順の名前は、`lock:`、`try-lock:`、`list`、`save:`、`prove`、`remove-worktree`、`write`、`commit`と、WIの状態を扱う`read-queue`、`start-processing`、`return-to-inbox`、`start-elsewhere`である。
統合の順番の反例は`lane-01:enter → lane-02:enter`の形で、`enter`（並ぶか確かめる）、`integrate`（統合）、`fail`（CIの失敗）、`block`（`blocked`の報告）、`fix`（候補の直し）、`die`（担当の終了）を使う。
検査の枠組みは`_World`である。
各行を実際のコードの分岐で起こりうるかを確かめ、起こらない行があれば検査の枠組み（統合の順番では`_World`、ほかは`_instrument`の差し替え、`_restore`の作り直し、前提）の誤りとして直す。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
欠陥の見逃しを防ぐため、`_violations`の性質変更は意図した契約変更の根拠（試験・設計文書・commit説明）がある場合に限定し、根拠がなければ実装または検査枠組みを直す。

## 追従

検証対象の操作で共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`verifies`へ加える。

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  本リポジトリでは、pyfltrの`ci`と`fast`のサブコマンド（`--review-static`、統合時の検証、CI、`make format`）が全スキルの記録を検査する。
  commit時は`verification-records`のhookが変更に当たるスキルの記録だけを検査し、`pyfltr run --commands=fast`は照合しない。
  未検証差分の通過を防ぐため、検証成功を確かめた後に限って`uv run --frozen pyfltr verification-sync --update .claude/skills/lane-allocation-interleavings/SKILL.md`で記録を進める。
- 登録・排他・Gitの状態へ新しい読み書きの経路を足したときは、`_instrument`で手順として止める。
  止めない経路の順序は列挙されない。
- 新しい回収・作成の経路（`atk lane recover`の再開、`--integration-worktree`の作成など）を性質の範囲へ入れるときは、シナリオを足し、上の変異で反例が出ることを確かめる。

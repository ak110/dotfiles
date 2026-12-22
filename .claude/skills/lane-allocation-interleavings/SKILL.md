---
verified-digest: a1b9218c60da8f02cc4c6ce6a9b1e00ad0d08e8e576f3502836e81db8f352ab5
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
  - 早期回収では送信と引き渡しの成立を前提とし、除去直前の書き込みは`lane_early_cleanup_test.py`で確かめる。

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

## シナリオと結果

全シナリオで違反はない。
次は検査していないか、列挙の外で試験が確かめる。

- 中断した登録（`atk lane recover`の後）を回収と並行させる順序は検査していない。
- 観測担当の記録（`lane_records.handoff_observations`）、CI修正の印（`mark_ci_fix`）、返却の記録（`record_returns`）、WIの採否・差し戻し・着手を、回収と並行させるシナリオはない。
- 途中成果の記録の追記（`atk wi edit`）を照合と並行させるシナリオはない。
- 上限は固定値へ差し替えるため、系統の解決（`lane_records.registered_branch`）は範囲外である。
  上限の算出は`lane_allocation_test.py`で確かめる。
- `returned-reuse-vs-delete`は着手時刻の履歴の取得を差し替える（返却時刻との比較は実行する）。
  履歴の読み取りは`lane_cleanup_test.py`で確かめる。
- WIの採用は、private-notesの同期を伴わない状態の書き換えで表す。
- 部分統合の後も処理を続けるWIの拒否はどのシナリオも通らない。
  分岐は`process_flow_deferred_publication_e2e_test.py`の次の2件で確かめる。
  `test_partial_integration_rejects_continuing_wi_commit_apart_from_deferred`と`test_malformed_observation_record_is_reported_as_deferred_mismatch`である。
- 延期観測の照合（`wi/deferred_merge.py`）は、部分クローンでは手元のGitオブジェクトだけを読み、replace参照と旧graftsを無視して祖先を判定する。
  この判定は`lane_deferred_metadata_test.py`で確かめる。
- 公開済みの系統を複数持つ構成（`lane_integration_published_test.py`）、残ったCLIを持つ構成（`lane_leftover_test.py`）、終わった担当が持つWI（`lane_claims_test.py`）はシナリオにない。
- 引き渡し、要約と重なる差し戻し、統合の強制終了はシナリオになく、`lane_handoff_test.py`・`process_flow_returned_publication_e2e_test.py`・`process_flow_e2e_test.py`で確かめる。
- 別の場所の所有の区別と、他会話リースの縮小・回収・統合・手動統合後の照合は`wi/lease_test.py`と`lane_foreign_lease_test.py`で確かめる。
- 待ちのあるWI、選定原本による割り当て、準備の失敗と縮小での返却は`lane_claims_test.py`で確かめる。
- 途中成果の記録から照合までは`process_flow_returned_publication_e2e_test.py`、延期は`process_flow_deferred_publication_e2e_test.py`で確かめる。
- 後続のレーンが統合した後に手前の候補を公開するシナリオはなく、`lane_publish_test.py`と`process_flow_publication_e2e_test.py`で確かめる。
- 公開のコマンドの工程の順と再開は`lane_publish_test.py`、計画の最終化は`lane_integration_plan_test.py`、必須検査の再実行の範囲は`lane_integration_rerun_test.py`で確かめる。
- 中断したレーンの番号の再利用と旧登録の回収は`lane_recover_reuse_test.py`、未送信のレーンの強制回収は`process_flow_publication_e2e_test.py`で確かめる。
- WI 1件の処置の区分（`lane_deferred.disposition`）は、どのシナリオも途中成果の宣言を通らないため`lane_disposition_test.py`で確かめる。
- 担当の終了の判定は、`lane_activity._exited_and_collected`を`session_registry_phase_test.py`、`worktree_activity`を`lane_activity_test.py`で確かめる。
  `released_delegate_leftovers`と`_orphaned_executors`の区分は試験で確かめていない。
- 回収した登録の集計（統合の組の識別、共有登録の分離、回収の中断と再試行、強制解放と24時間の保持）は`retired_lane_metrics_test.py`で確かめる。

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

検査の場所には終了待ちの記録がなく、終了待ちの間の拒否は通らない。
拒否する組は`agent-toolkit/agent_toolkit/_atk/loop/drain_test.py`で直接確かめる。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
未検出と判定不能（時間切れなど）を分け、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `conversation-owner`: `lane_records.processing_wis`を、操作する会話がレーンを作った会話と違えば保持の理由を返す版（持ち主を作った会話のIDで判定する版）へ差し替える。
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

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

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

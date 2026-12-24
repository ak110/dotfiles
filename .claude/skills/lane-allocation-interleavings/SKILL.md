---
name: lane-allocation-interleavings
user-invocable: false
description: >
  レーンの割当（`agent-toolkit/agent_toolkit/_atk/lane_create.py`・`lane_records.py`・`wi/assignments.py`の番号と上限、割当のWI、排他）、割り当てたWIの着手と返却（`lane_claims.py`）、
  レーンの仕上がりの取り込み（`lane_submit.py`・`lane_integration.py`）、公開前の照合（`lane_publication.py`・`lane_deferred.py`・`wi/partial_record.py`）、統合工程・入力差替え（`lane_integration_steps.py`・`lane_integration_input.py`・`lane_treatments.py`）、
  マージキューの「入れる」（`lane_merge_queue.py`）、作業ツリーの使用判定（`worktree_usage.py`）と回収（`lane_cleanup.py`・`lane_worktree_cleanup.py`・`lane_retirement.py`）の扱いを変える時と、
  それらへ触れた変更を検査せずに取り込んだ後に、並行する作成・取り込み・回収・持ち主の交代の全ての順序で、
  WIの二重の割当、上限外の配置、成果の喪失、使い終えた枠の取り残し、処置を終えていないWIの公開、割り当てと処理中の食い違い、マージキューの変更の喪失や二重の採用が起きないかを確かめる時に起動する。
---

# レーンの割当・取り込み・回収の網羅検査

このスキルが扱う網羅検査は、process-loopと単回実行のprocess-wiが並行してレーンを作り、取り込み、回収しても、どの実行順序でもレーンの枠とWIの割当の約束が破れないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py`は有界の網羅検査である。
実際の`lane_create.create`・`lane_submit.submit`・`lane_cleanup.cleanup`と実Gitで、2つの主体の手順の順序をすべて列挙して性質を確かめる。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担う。
変異の適用、反例の扱い、対象を変えた後の追従、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「網羅検査の変異と記録」に従う。
重要経路の一覧`scripts/golden_paths.json`の`process-loop-lanes`がこのスキルを`formal_verification`に持つ。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_LANE_INTERLEAVINGS=all uv run --frozen pytest -s -n0 -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py
```

- 変数がないときは全シナリオが`skip`になる。
  シナリオごとに実Gitの作業ツリーを作り直すため約1分かかり、通常の試験から外している。
- 出力はシナリオごとに、順序の数、所要、主体ごとの結果（作成・再利用・拒否・回収・保持・取り込みの相、未取り込みのcommitの有無）の分布、違反した性質、性質ごとの最初の反例（主体と手順の列）である。
- 既知の誤りの版は`AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT=conversation-owner`を足して実行する（下の「検査が働く証拠」）。

## 対応と前提

- 主体は、作成（`lane_create.create`）、取り込み（`lane_submit.submit`が統合先へ取り込む経路）、回収（`lane_cleanup.cleanup`）、公開前の照合（`lane_publication.check`）を呼ぶ会話A・B・Cである。
  会話は呼び出しの`callers`で区別し、プロセスの環境変数は使わない。
- 1手順は次のどれかである。
  - 排他の取得: 割当ごとの`lane_records.lane_locked`、統合先と配置の`lane_records._keyed_locked`（`target_locked`・`placement_locked`）。
    回収が使う非待機の取得（`blocking=False`）は、保持中なら取得せずに失敗する1手順とする。
  - 登録の一覧（`lane_records.list_resources`）、保存（`lane_records.save`）、登録の移動（`lane_records.retire_record`）。
  - 取り込み済みの判定（`lane_retirement.prove`）、作業ツリーの除去（`lane_worktree_cleanup.remove_registered_worktree`）、レーンの作業ツリーでの1回の書き込み（未commitの変更）と1回のcommit。
  - 仕上がりの記録の保存（`lane_submit._save`）。
  - 公開する主体による、候補にする統合先の先端の読み取りと、その候補の照合（それぞれ1手順）。
  - 割り当てるWIの状態と所有の読み取り（`lane_claims._plan`）、着手か返却（`transition_entries`）、別の場所の会話による着手（それぞれ1手順）。
- 前提:
  - 実際のファイルロックは検査の排他の内側で取るため、主体はファイルロックで待たない。
    非待機の取得は、検査の保持表を読んだ後に排他を取るまでの間に他の主体が先に取ると、失敗せずに待つ。
    この順序は「他の主体が解放した後に取得した」順序と同じ結果になる。
  - 割当のWIの所有（`wi.lease.current_leases`）と上限（`lane_records.lane_limit`）は、シナリオごとの固定値へ差し替える。
    着手と返却を手順に含むシナリオ（`start-vs-elsewhere`・`discard-vs-create`）では、所有をWIのファイルから読む。
    private-notesの同期と上限の算出は範囲の外とする（同期の順序は`.claude/skills/git-sync-interleavings/SKILL.md`）。
    着手と返却は、状態と所有を確かめて書く結果だけを1手順で表す。
  - 1つの会話は操作を1つずつ行う。
    同じ会話が`--discard`と同じWIの作成を同時に行うと、WIが割り当てに入ったまま`inbox`へ戻る順序がある。
    この順序は範囲の外で、レーンの担当の着手で`processing`へ戻る。
  - 作業ツリーを使うプロセスの検査（`worktree_usage.worktree_activity`）は実際の判定を使い、試験の外のプロセスは作業ツリーを使わない。
  - 範囲は主体2つ、割当2つ、WI2件、統合先branch1つ、手順・hook・準備の出力のないレーンである。
  - 早期回収では送信の成立を前提とし、除去直前の書き込みは`lane_early_cleanup_test.py`で確かめる。

### 公開担当と組の境界

`test_publisher_order`は次の3シナリオ（計15通り）を追加で列挙する。
初回登録の主体は別々のGit複製を使い、移転と組の検査は共有記録の更新と判定をそれぞれ1手順とする。
判定を終えた後の変更は次の判定から効くものとし、判定と統合先の更新の間に起きる通信障害やGitの競合は扱わない。

- `claim`: ホスト・ユーザーが同じでOSが異なる2か所で、実際の`publisher._save`から隔離した共通のoriginへ登録する。
  各主体の取得と候補作成から送信・再取得までを2手順に分けて`ThreadExplorer`で列挙し、先に確定した担当を読めた側は送信しない（6通り）。
- `move`: 担当の移転、旧担当と新担当の常駐での取り込み直前の判定（`publisher_gate.require_publisher`）の全順列を調べる（6通り）。
  場所と担当の照会結果を差し替え、統合先への書き込みは行わない。
- `group`: 同じ一時ブランチを指す2件に3件目が加わる時点を、割当の照合（`lane_claims._snapshot`）の前、割当と取り込みの照合（`lane_merge_groups.require_complete`）の間、取り込みの照合後に置く（3通り）。
  不足があれば最初の照合で止め、足りない名前も確かめる。
  `公開後の確認`だけを残すWIは組の不足に数えない（`lane_merge_groups.missing`）。
  この除外は列挙せず、`lane_claims_test.py`の試験で確かめる。

### マージキュー

`agent-toolkit/agent_toolkit/_atk/lane_merge_queue_interleaving_test.py`は、実際の`lane_merge_queue.land`を、統合先・WI・検証をメモリーに置いて動かす。
常に全範囲を通常の試験で動かす（1秒ほど）。

- 主体は、同じ`develop`から別々の候補を作った担当AとB（公開担当の交代や、2か所のスーパーバイザーで二重に起動した場合に当たる）と、WIを保留にするユーザーUである。
- 1手順は、統合先の取得、列の読み取り（統合先とWIで2手順）、検証の終わり、push、WIの採用、WIの保留である。
- シナリオは、同じ変更を含む候補（`same-changes`）、別の変更（`other-change`）、検証の間の取り消し（`canceled`）、Aがpushの直後に止まる場合（`killed-after-push`）の4つである。
- pushの直前の読み直しより後の取り消しは間に合わない。
  変更は入り、WIは保留のまま残って、保留を解いた後に採用になる。
- 範囲の外: 候補の形と中身の検査、枝の先端の更新、実Gitでのpushの拒否は`lane_merge_queue_test.py`で確かめる。
  スーパーバイザーが担当を1人だけ起こすことは`loop/merge_queue_worker_test.py`で確かめる。

## 性質と害

性質は、`docs/development/design-lanes.md`と、`lane_create.py`・`lane_cleanup.py`・`lane_worktree_cleanup.eligibility`のdocstringから導いた。

| 性質 | 破れたときの害 | シナリオ |
| --- | --- | --- |
| 性質1: 同じ統合先で未処置のWIを2つの割当が持たない。失敗した作成は割当のWIを実行前へ戻す | 2つの担当が同じWIを実装し、取り込みで衝突するか片方の成果が無駄になる。失敗した作成のWIが残り、別の割当へ回せなくなる | `same-wi`、`failed-reuse-vs-create` |
| 性質2: 新しい配置の番号は上限以内で、空きがあればどれかの作成は成功する | 上限外の番号のレーンが増え、資源とレビューの枠を超える。空きがあるのにすべて拒否すれば処理が止まる | `limit`、`same-wi` |
| 性質3: 準備を終えた枠のうち、割当の全WIの処置を確かめていない枠を回収しない（準備未完了の枠は変更がないときだけ回収する）。取り込みとWIの採否を終えた後は、採否が確定したWIと、返却の記録の後に着手し直していないinboxのWIを処置済みに数えるが、その枠も未commit・未追跡の変更があれば回収しない。作成・再利用が成功した主体の作業ツリーと未commitの変更が、成果の取り込み前に消えず、未取り込みのcommitがどのbranchからも辿れなくならない | 引き継いだ担当の作業場と成果が失われる | `reuse-vs-delete`、`partial-reuse-vs-delete`、`returned-reuse-vs-delete` |
| 性質4: 取り込みと回収のどの順序でも、レーンの成果のcommitが統合先かレーンのbranchから辿れ、取り込みが成功したら統合先が成果を含み、統合先が成果を含むなら失敗と返さない。回収したレーンの仕上がりの記録は、登録の場所に残らない | 取り込み途中の回収で成果が失われる。終わった取り込みを失敗と報告し、担当がやり直す。後で同じ番号のレーンが、前のレーンの記録を自分の結果として読まれる | `integrate-vs-delete`、`resume-vs-delete` |
| 性質5: 作った会話が終わっても、使い終えた枠は他の会話の回収で解放される。割当のWIを別の会話が処理中（所有のあるprocessing）なら回収しない | 枠が誰にも回収されずに番号を占め続ける。処理中の作業場が消える | `handover`、`handover-early`、`handover-leased` |
| 性質6: 公開範囲（最初の統合先の先端から候補まで）に処置を終えていないWIのcommitがあれば公開前の照合を通らず、全て終えていれば通る。判定は照合のコードを使わず、commitの本文とWIの状態から求める | WIの採否を終えていないレーンの変更が公開される。正しい公開が止まる | `integrate-vs-publish`（並行する照合）、統合先が進んだ全シナリオ（終了時の照合） |
| 性質7: 割り当てたWIのうち着手できるもの（冷却期限・回答などの待ちも採否の確定もないもの。シナリオのWIは全てこれに当たる）は、割り当てた会話が処理中にしている。どの割り当てにもないWIを、操作した会話が処理中のまま残さない（別の場所の会話が処理中にしたWIを除く）。判定は着手と返却のコードを使わず、登録とWIのファイルから求める | 別の場所から未割当に見えて同じWIを二重に処理する。担当のいないWIが処理中のまま残り、次の割り当てに出ない | `start-vs-elsewhere`、`discard-vs-create` |
| 性質8: 初回登録の両者の返却値と共有先の担当が一致する | 公開を2か所で始める | `claim` |
| 性質9: 取り込みの判定時に担当の場所だけが進む | 移転後も旧担当が取り込むか、新担当が止まる | `move` |
| 性質10: その時点の組がそろう時だけ割当と取り込みの照合を通る | 未割当のWIの変更が混入する | `group` |
| 性質11: 検証に合格した候補だけが統合先へ入る | 壊れた変更が`develop`に入る | マージキューの全シナリオ |
| 性質12: 統合先に入った変更は、別の担当の「入れる」で消えない | 公開前の変更が失われる | マージキューの全シナリオ |
| 性質13: 検証の間に取り消した変更は入らない | ユーザーが止めた変更が公開される | `canceled` |
| 性質14: 採用になるのは入った変更のWIだけで、1回だけである。担当がpushの直後に止まっても、次の担当が採用を終える | 入っていない変更が採用済みと記録されるか、入った変更のWIが残り続ける | マージキューの全シナリオ |
| 性質15: 取り込める変更があれば、どれかは入る | マージキューが進まなくなる | マージキューの全シナリオ |
| 停止: どの順序でも、すべての主体が例外も待ち続けもせずに終わる（CLIが終了2で報告する失敗は結果として扱う） | 作成・取り込み・回収がロック待ちで止まる | すべて |

## シナリオと範囲外

全シナリオで違反はない。
次は検査していないか、列挙の外で試験が確かめる。

- 中断した登録（`atk lane delete --suspend`の後）を回収と並行させる順序は検査していない。
- 観測担当の記録（`lane_records.handoff_observations`）、CI修正の印（`mark_ci_fix`）、返却の記録（`record_returns`）、WIの採否・差し戻し・着手を、回収と並行させるシナリオはない。
- 途中成果の記録の追記（`atk wi edit`）を照合と並行させるシナリオはない。
- 上限は固定値へ差し替えるため、系統の解決（`lane_records.registered_branch`）は範囲外である。
  上限の算出は`lane_allocation_test.py`で確かめる。
- `returned-reuse-vs-delete`は着手時刻の履歴の取得を差し替える（返却時刻との比較は実行する）。
  履歴の読み取りは`lane_cleanup_test.py`で確かめる。
- WIの採用は、private-notesの同期を伴わない状態の書き換えで表す。
- 指定した扱いと、扱いを決められないWIの拒否はどのシナリオも通らない。
  条件の全ての組は`lane_treatments_test.py`、混ざったレーンの通しと差し戻したWIの着手し直しは`process_flow_treatments_e2e_test.py`で確かめる。
- 今回は扱わないWIのcommitと、中身の足りない観測の記録の拒否はどのシナリオも通らない。
  分岐は`process_flow_deferred_publication_e2e_test.py`の次の2件で確かめる。
  `test_integration_rejects_commit_of_left_wi`と`test_malformed_observation_record_is_reported_as_deferred_mismatch`である。
- 延期観測の照合（`wi/deferred_merge.py`）は、部分クローンでは手元のGitオブジェクトだけを読み、replace参照と旧graftsを無視して祖先を判定する。
  この判定は`lane_deferred_metadata_test.py`で確かめる。
- 公開済みの系統を複数持つ構成（`lane_integration_published_test.py`）、残ったCLIを持つ構成（`lane_leftover_test.py`）、終わった担当が持つWI（`lane_claims_test.py`）はシナリオにない。
- 確かめている間にほかの担当がレーンへ足すcommitはシナリオになく、`lane_submit_test.py`の`test_a_commit_added_while_submitting_is_not_integrated`で、mergeの前・mergeの後・検証中の3つの時点を確かめる。
- 次はシナリオになく、試験で確かめる。
  枝で渡す経路は`lane_push_test.py`、統合先が進んだ時の取り込み直しは`lane_submit_test.py`で確かめる。
  要約と重なる差し戻しは`process_flow_returned_publication_e2e_test.py`、取り込みの強制終了は`process_flow_e2e_test.py`で確かめる。
- 別の場所の所有の区別と、他会話の所有の縮小・回収・取り込み・手動取り込み後の照合は`wi/lease_test.py`と`lane_foreign_lease_test.py`で確かめる。
- 待ちのあるWI、準備の失敗と縮小での返却は`lane_claims_test.py`で確かめる。
- 途中成果の記録から照合までは`process_flow_returned_publication_e2e_test.py`、延期は`process_flow_deferred_publication_e2e_test.py`で確かめる。
- 後続のレーンが取り込んだ後に手前の候補を公開するシナリオはなく、`lane_publish_test.py`と`process_flow_publication_e2e_test.py`で確かめる。
- 公開のコマンドの工程の順と再開は`lane_publish_test.py`、保存した計画と未保存の計画があるレーンの取り込みは`lane_integration_plan_test.py`、必須検査の再実行の範囲は`lane_integration_rerun_test.py`で確かめる。
- 中断したレーンの番号の再利用と旧登録の回収は`lane_recover_reuse_test.py`、未送信のレーンの強制回収は`process_flow_publication_e2e_test.py`で確かめる。
- WI 1件の処置の区分（`lane_deferred.disposition`）は、どのシナリオも途中成果の宣言を通らないため`lane_disposition_test.py`で確かめる。
- 担当の終了の判定は、`worktree_usage._exited_and_collected`を`session_registry_phase_test.py`、`worktree_activity`を`worktree_usage_test.py`で確かめる。
  `released_delegate_leftovers`と`_orphaned_executors`の区分は試験で確かめていない。
- 回収した登録の集計（取り込みの組の識別、共有登録の分離、回収の中断と再試行、強制解放と24時間の保持）は`retired_lane_metrics_test.py`で確かめる。

| シナリオ | 主体 | 結果 |
| --- | --- | --- |
| `limit`（上限1） | A: `lane-<X>`を`--wi X`で作成、B: `lane-<Y>`を`--wi Y`で作成 | どちらか一方だけが作成 |
| `same-wi`（上限2） | A: `lane-<X>`を`--wi X`、B: `lane-<Y>`を`--wi Y --wi X`で作成 | どちらか一方だけが作成 |
| `reuse-vs-delete` | 開始HEADのままの`lane-<X>`（Aが作成、WIは未処置）を、Aが同じ割当識別子で再利用して未commitの変更を書いてcommitし、Bが回収 | 再利用・commit・保持 |
| `partial-reuse-vs-delete` | `--wi X --wi Y`の`lane-<X>`で、Xだけを取り込んで採否を終えた枠を、Aが再利用して未commitの変更を書いてcommitし、Bが回収 | 再利用・commit・保持 |
| `handover` | Aが作り全WIを取り込んで採否を終えた`lane-<X>`を、BとCが並行して通常回収 | どちらか一方だけが回収 |
| `handover-early` | 同上で、BとCが送信の後に早期回収 | どちらか一方だけが回収 |
| `handover-leased` | `handover`と同じ通常回収で、XをAが所有する | 両方とも保持 |
| `integrate-vs-delete` | commitを持つ`lane-<X>`を、Aが`atk lane submit`で取り込み、Bが回収 | 取り込みの後の回収か、回収の判定が先で保持 |
| `resume-vs-delete` | `integrate-vs-delete`と同じレーンで、統合先を更新した直後にWIの採否の前で止まった取り込みを、Aが同じ`atk lane submit`で続け、Bが回収 | 採用の後の回収か、回収の判定が先で保持 |
| `integrate-vs-publish` | `integrate-vs-delete`と同じ取り込みと並行して、Bが統合先の先端を読んで公開前の照合を行う | 採用の後の照合だけが通り、取り込み前・採用前・候補が古い照合を拒否 |
| `failed-reuse-vs-create` | `--wi X --wi Y`でXだけを取り込んで採否を終え、branchが統合先より先行した`lane-<X>`を、Aが`--wi Z`で再開して早送りで失敗し、Bが`lane-<Y>`を`--wi Z`で作成 | Aは拒否、Bは作成。Aが先にZを保存した順序ではBも拒否（Aの失敗後の再実行で作成できる） |
| `returned-reuse-vs-delete` | `--wi X --wi Y`でXだけを取り込んで採否を終え、Yを成果なしで返した（返却の記録があるinbox）`lane-<X>`を、Aが再利用して未commitの変更を書いてcommitし、Bが回収 | 再利用・commit・保持か、回収の後にAが新しく作成 |
| `start-vs-elsewhere` | Aが`lane-<X>`を`--wi X --wi Y`で作成し、別の場所のCが、割り当ての登録を見ずにXへ着手 | Cの着手が先ならAはXを外してYだけで作成、Aの着手が先ならCは拒否 |
| `discard-vs-create` | Aが作った`lane-<X>`（X）を、Aが`--discard`で回収し、Bが`lane-<Y>`を`--wi X`で作成 | Aの回収とBの作成か、Aの回収だけでBは拒否（Xは`inbox`へ戻り、Bの再実行で作成できる） |

検査の場所には終了待ちの記録がなく、終了待ちの間の拒否は通らない。
拒否する組は`agent-toolkit/agent_toolkit/_atk/loop_state/drain_test.py`で直接確かめる。

## 検査が働く証拠

変異は、変数`AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `conversation-owner`: `lane_records.processing_wis`を、操作する会話がレーンを作った会話と違えば保持の理由を返す版（持ち主を作った会話のIDで判定する版）へ差し替える。
  期待する失敗は、`handover`で本書「性質と害」の性質5が破れる（BもCも回収できない）ことである。
  通常の範囲（変数なし）は全シナリオが`skip`のため、拡張の範囲（`AGENT_TOOLKIT_LANE_INTERLEAVINGS=all`）で`handover`だけを実行する。
- `result-reads-worktree`: `lane_submit.submit`を、排他を離した後に作業ツリーの存在を求める版へ差し替える。
  期待する失敗は、`integrate-vs-delete`で性質4が破れる（取り込みの後に回収された作業ツリーを読み、終わった取り込みを失敗と返す）ことである。
  `integrate-vs-delete`だけを実行する。
- `report-after-release`: `lane_submit`を、仕上がりの記録を排他を離した後に保存する版へ差し替える。
  期待する失敗は、`resume-vs-delete`で性質4が破れる（回収の後に保存した記録が登録の場所に残る）ことである。
  `resume-vs-delete`だけを実行する。
- `publication-ignores-state`: `lane_publication._settlement`を、WIの状態と記録を読まずに全て採用済みとする版へ差し替える。
  期待する失敗は、`integrate-vs-publish`で性質6が破れる（採用の前の照合が通る）ことである。
  `integrate-vs-publish`だけを実行する。
- `claim-ignores-holder`: `lane_records.foreign_holders`を、別の会話や場所の所有を返さない版へ差し替える。
  期待する失敗は、`start-vs-elsewhere`で性質7が破れる（別の場所が処理中のWIを割り当てに残す）ことである。
  `start-vs-elsewhere`だけを実行する。
- `discard-keeps-started`: `lane_claims.release`を、何も戻さない版へ差し替える。
  期待する失敗は、`discard-vs-create`で性質7が破れる（回収した割り当てのWIが処理中のまま残る）ことである。
  `discard-vs-create`だけを実行する。
- `claim-local`: 初回登録後に共有先を無視し自分の場所を返すと、`claim`で性質8が破れる。
- `stale-publisher`: 移転後も旧担当を返すと、`move`で性質9が破れる。
- `partial-group`: 不足を常に空とすると、`group`で性質10が破れる。

マージキューの変異は、変数`AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT`で当てる。

- `push-without-lease`: 統合先が候補を作った時のままかを確かめずにpushすると、`other-change`で性質12が破れる。
- `skip-reread`: 検証の後に列を読み直した結果を使わないと、`canceled`で性質13が破れる。
- `adopt-before-check`: 検証の前に採用すると、`same-changes`で性質14が破れる。

## 反例の読み方

反例の各行は、主体と、その主体が止まった手順の名前である。
手順の名前は次のとおりである。

- 排他と登録: `lock:`、`try-lock:`、`list`、`save:`、`prove`、`remove-worktree`、`write`、`commit`。
- WIの状態: `read-queue`、`start-processing`、`return-to-inbox`、`start-elsewhere`。
- 仕上がりの記録: `report`（変異では`read-worktree`、`report-late`）。

起こらない手順がある時に疑う検査の枠組みは、`_instrument`の差し替え、`_restore`の作り直し、前提である。

## 追従

- 登録・排他・Gitの状態へ新しい読み書きの経路を足したときは、`_instrument`で手順として止める。
  止めない経路の順序は列挙されない。
- 新しい回収・作成の経路（`atk lane delete --suspend`の後の再開、`--integration-worktree`の作成など）を性質の範囲へ入れるときは、シナリオを足し、上の変異で反例が出ることを確かめる。

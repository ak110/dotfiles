---
name: lane-allocation-interleavings
user-invocable: false
description: >
  レーンの番号・上限・割当・排他、WIの着手と返却、取り込み、公開前の照合、統合工程と入力の差し替え、マージキュー、作業ツリーの使用判定と回収を変える時と、
  対象ファイルの変更を検査せずに取り込んだ後に、並行する作成・取り込み・回収・持ち主の交代の全ての順序で、
  WIの二重の割当、上限外の配置、成果の喪失、使い終えた枠の取り残し、処置を終えていないWIの公開、割り当てと処理中の食い違い、マージキューの変更の喪失や二重の採用が起きないかを確かめる時に起動する。
  次のどのファイルを変える時も対象（`agent-toolkit/agent_toolkit/`からの相対パス）:
  `_atk/lane_claims.py`、
  `_atk/lane_cleanup.py`、
  `_atk/lane_create.py`、
  `_atk/lane_integration.py`、
  `_atk/lane_integration_input.py`、
  `_atk/lane_integration_steps.py`、
  `_atk/lane_merge_groups.py`、
  `_atk/lane_merge_queue.py`、
  `_atk/lane_publication.py`、
  `_atk/lane_records.py`、
  `_atk/lane_retirement.py`、
  `_atk/lane_settlement.py`、
  `_atk/lane_submit.py`、
  `_atk/lane_treatments.py`、
  `_atk/lane_worktree_cleanup.py`、
  `_atk/loop/retired_lane_metrics.py`、
  `_atk/publisher.py`、
  `_atk/publisher_gate.py`、
  `_atk/wi/assignments.py`、
  `_atk/wi/partial_record.py`、
  `_atk/worktree_usage.py`。
---

# レーンの割当・取り込み・回収の総当たり試験

このスキルが扱う総当たり試験は、process-loopと単回実行のprocess-wiが並行してレーンを作り、取り込み、回収しても、どの実行順序でもレーンの枠とWIの割当の約束が破れないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py`は有界の総当たり試験である。
実際の`lane_create.create`・`lane_submit.submit`・`lane_cleanup.cleanup`と実Gitで、2つの主体の手順の順序をすべて列挙して性質を確かめる。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担う。
準備と手順の止め方は`agent-toolkit/agent_toolkit/_testing/lane_allocation_world_support.py`にある。
並行する順序の性質と判定は同じ場所の`lane_allocation_judgment_support.py`、公開担当と組の性質は試験ファイルにある。
変異の適用、反例の扱い、対象を変えた後の追従、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「総当たり試験の変異と記録」に従う。
主要な流れの一覧`scripts/golden_paths.json`の`process-loop-lanes`がこのスキルを`formal_verification`に持つ。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_LANE_INTERLEAVINGS=all uv run --frozen pytest -s -n0 -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/lane_allocation_interleaving_test.py
```

- 変数がないときは全シナリオが`skip`になる。
  シナリオごとに実Gitの作業ツリーを作り直すため5分ほどかかり、通常の試験から外している。
- 出力はシナリオごとに、順序の数、所要、主体ごとの結果の分布である。
  失敗した時は、破れた性質と害、最初の反例（主体と手順の列）を示す。

## 対応と前提

- 主体は、作成（`lane_create.create`）、取り込み（`lane_submit.submit`が統合先へ取り込む処理）、回収（`lane_cleanup.cleanup`）、公開前の確認（`lane_publication.check`）を呼ぶ会話A・B・Cである。
  会話は呼び出しの`callers`で区別し、プロセスの環境変数は使わない。
- 1手順は次のどれかである。
  - 排他の取得: 割当ごとの`lane_records.lane_locked`、統合先と配置の`lane_records._keyed_locked`（`target_locked`・`placement_locked`）。
    割当ごとの排他は、取得の前に使用者を確かめる手順と、解放の手順も置く（解放を置かないと、保持中に断られる順序が列挙から省かれる）。
    回収が使う非待機の取得（`blocking=False`）は保持中なら、作成と取り込みの取得は`atk lane submit`の保持中なら、取得せずに失敗する。
  - 登録の一覧（`lane_records.list_resources`）、保存（`lane_records.save`）、登録の移動（`lane_records.retire_record`）、残った記録の掃除（`lane_records.sweep`）。
  - 取り込み済みの判定（`lane_retirement.prove`）、作業ツリーの除去（`lane_worktree_cleanup.remove_registered_worktree`）、レーンの作業ツリーでの1回の書き込み（未コミットの変更）と1回のコミット。
  - 仕上がりの記録の保存（`lane_submit._save`）。
  - 公開する主体による、候補にする統合先の先端の読み取りと、その候補が公開できるかの確認（それぞれ1手順）。
  - 割り当てるWIの状態と所有の読み取り（`lane_claims._plan`）、着手か返却（`transition_entries`）、別の場所の会話による着手（それぞれ1手順）。
- 前提:
  - 実際のファイルロックは試験側が管理する排他の内側で取るため、主体はファイルロックで待たない。
    作成と取り込みがほかの操作を待つ時間の上限（60秒）には届かず、届いた時は、保持中に断られる順序と同じく何も変えずに終わる。
    非待機の取得は、試験側の保持表を読んだ後に排他を取るまでの間に他の主体が先に取ると、失敗せずに待つ。
    この順序は「他の主体が解放した後に取得した」順序と同じ結果になる。
  - 割当のWIの所有（`wi.lease.current_leases`）と上限（`lane_records.lane_limit`）は、シナリオごとの固定値へ差し替える。
    上限の固定値は、通常のレーンと余り枠のレーンのそれぞれに当てる。
    着手と返却を手順に含むシナリオ（`start-vs-elsewhere`・`discard-vs-create`）では、所有をWIのファイルから読む。
    private-notesの同期と上限の算出は範囲の外とする（同期の順序は`.claude/skills/git-sync-interleavings/SKILL.md`）。
    着手と返却は、状態と所有を確かめて書く結果だけを1手順で表す。
  - 1つの会話は操作を1つずつ行う。
    同じ会話が`--discard`と同じWIの作成を同時に行うと、WIが割り当てに入ったまま`inbox`へ戻る順序がある。
    この順序は範囲の外で、レーンの担当の着手で`processing`へ戻る。
  - 作業ツリーを使うプロセスの確認（`worktree_usage.worktree_activity`）は実際の判定を使い、試験の外のプロセスは作業ツリーを使わない。
  - 範囲は主体2つ、割当2つ、WI2件、統合先ブランチ1つ、手順・フック・準備の出力のないレーンである。
  - 早期回収では送信の成立を前提とする。

### 公開担当と組の境界

`test_publisher_order`は次の3シナリオ（計15通り）を追加で列挙する。
初回登録の主体は別々のGit複製を使い、移転と組のシナリオでは共有記録の更新と判定をそれぞれ1手順とする。
判定を終えた後の変更は次の判定から反映されるものとし、判定と統合先の更新の間に起きる通信障害やGitの競合は扱わない。

- `claim`: ホスト・ユーザーが同じでOSが異なる2か所で、実際の`publisher._save`から隔離した共通のoriginへ登録する。
  各主体の取得と候補作成から送信・再取得までを2手順に分けて`ThreadExplorer`で列挙し、先に確定した担当を読めた側は送信しない（6通り）。
- `move`: 担当の移転、旧担当と新担当の常駐での取り込み直前の判定（`publisher_gate.require_publisher`）の全順列を調べる（6通り）。
  場所と担当の照会結果を差し替え、統合先への書き込みは行わない。
- `group`: 同じ一時ブランチを指す2件に3件目が加わる時点を、割当時の確認（`lane_claims._snapshot`）の前、割当と取り込みの確認（`lane_merge_groups.require_complete`）の間、取り込みの確認後に置く（3通り）。
  不足があれば最初の確認で止め、足りない名前も確かめる。

### マージキュー

`agent-toolkit/agent_toolkit/_atk/lane_merge_queue_interleaving_test.py`は、実際の`lane_merge_queue.land`を、統合先・WI・検証をメモリーに置いて動かす。
下のシナリオを、通常の試験で常に全部動かす。

- 主体は、同じ`develop`から別々の候補を作った担当AとB（公開担当の交代や、2か所のスーパーバイザーで二重に起動した場合に当たる）と、WIを保留にするユーザーUと、採番を`develop`へ戻すリリースRである。
- 1手順は、統合先の取得、マージキューの読み取り（統合先とWIで2手順）、検証の終わり、統合先が進んだ分の判定、プッシュ、WIの採用、WIの保留、リリースの戻しである。
- プッシュの直前の読み直しより後の取り消しは間に合わない。
  変更は入り、WIは保留のまま残って、保留を解いた後に採用になる。
- 判定とプッシュの間にリリースが戻るとプッシュは断られ、同じ引数の再実行で入る。
- Uは`canceled`、Rは`release`のシナリオだけに加わる。
- 範囲の外: WIの保留かプッシュ後の強制終了とリリースの戻しが重なる順序、候補の形と中身のチェック、採番と合わせたコミットの中身、`master`へのマージから戻しまでの待ち、ブランチの先端の更新、実Gitでのプッシュの拒否、スーパーバイザーが担当を1人だけ起こすこと。
  マージキューの操作を、Gitの現物を使わずに組み立てているためである。

## 性質と害、試験が働く証拠

試験ごとの性質と破れた時の害、変異の名前・ねらい・期待する違反は、次で出す。

```bash
uv run --frozen python scripts/run_interleaving_mutants.py --list --file lane_allocation_interleaving_test.py --file lane_merge_queue_interleaving_test.py
```

`--list`と`--file`の代わりに変異の名前を渡すと、その変異を当てて検出を確かめる。

性質は、`docs/development/design-lanes.md`と、`lane_create.py`・`lane_cleanup.py`・`lane_worktree_cleanup.eligibility`のdocstringから導いた。

## 範囲外

次はシナリオになく、代わりに確かめる試験も特定していない。

- 中断した登録（`atk lane delete --suspend`の後）を、回収と並行させる順序。
- CI修正の印（`mark_ci_fix`）、返却の記録（`record_returns`）、WIの採否・差し戻し・着手を、回収と並行させる順序。
- 途中成果の記録の追記（`atk wi edit`）を、公開前の確認と並行させる順序。
- 担当の終了の判定のうち、`released_delegate_leftovers`と`_orphaned_executors`の区分。

次は、値を固定するか単純な操作へ替えたため、範囲の外である。

- 上限の算出とブランチの解決（`lane_records.registered_branch`）: 上限は固定値へ差し替える。
- 着手時刻の履歴の読み取り: `returned-reuse-vs-delete`で取得を差し替える（返却時刻との比較は実行する）。
- WIの採用に伴うprivate-notesの同期: 採用は状態の書き換えだけで表す。

次はどのシナリオも通らず、対象の関数の試験が直接確かめる。

- 取り込みで指定した扱い、扱いを決められないWIと今回は扱わないWIのコミットの拒否、処置の区分（`lane_settlement.disposition`）。
- 差し戻しと途中成果の記録から、公開前にその記録を確かめるまで、差し戻したWIの着手し直し、待ちのあるWI、準備の失敗と縮小での返却。
- 公開済みのブランチを複数持つ構成、残ったCLIを持つ構成、終わった担当が持つWI。
- 確かめている間にほかの担当がレーンへ足すコミット（マージの前・マージの後・検証中）、統合先が進んだ時の取り込み直し、取り込みの強制終了、必須のチェックの再実行の範囲、以前のバージョンで作った計画があるレーンの取り込み。
- ブランチで渡す処理、ブランチで渡した時のレビューの表の保存と、渡した後のレーンへ割り当て直しても渡したWIに着手しないこと。
- 別の場所の所有の区別と、他会話の所有の縮小・回収・取り込み・手動取り込み後の確認。
- 後続のレーンが取り込んだ後の手前の候補の公開、公開のコマンドの工程の順と再開。
- 中断したレーンの番号の再利用、旧登録の回収、未送信のレーンの強制回収、早期回収の除去直前の書き込み。
- 作業ツリーの使用と担当の終了の判定（`worktree_usage.worktree_activity`・`_exited_and_collected`）。
- 回収した登録の集計（取り込みの組の識別、共有登録の分離、回収の中断と再試行、強制解放と24時間の保持）。
- 終了待ちの間の拒否: 総当たり試験を動かす場所には終了待ちの記録がない。

## 追従

- 反例の各行は、主体と、その主体が止まった手順の名前である。
  起こらない手順がある時に見直す試験の枠組みは、`instrument_lanes`の差し替え、`restore_world`の作り直し、前提である。
- 登録・排他・Gitの状態へ新しい読み書きの処理を足したときは、`instrument_lanes`で手順として止める。
  止めない処理の順序は列挙されない。
- 新しい回収・作成の処理（`atk lane delete --suspend`の後の再開、`--integration-worktree`の作成など）を性質の範囲へ入れるときは、シナリオと、それを破る変異を足す。

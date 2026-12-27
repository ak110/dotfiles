---
name: git-sync-interleavings
user-invocable: false
description: >
  private-notesのGit同期（排他、取得、送信、コミット、分岐の合成）、WIの適用直前の照合と保存順序、退避と再開、添付、旧形式の移行、連番の決定、伝言の配送を変える時と、
  対象ファイルの変更を検査せずに取り込んだ後に、並行する複数の実行主体の全ての順序で更新が失われないかを確かめる時に起動する。
  次のどのファイルを変える時も対象（`agent-toolkit/agent_toolkit/`からの相対パス）:
  `_atk/config_shared_merge.py`、
  `_atk/detached_commit.py`、
  `_atk/git_sync.py`、
  `_atk/git_sync_diagnostics.py`、
  `_atk/git_sync_lock.py`、
  `_atk/interrupted_save.py`、
  `_atk/loop/message_box.py`、
  `_atk/message_records.py`、
  `_atk/notes_merge.py`、
  `_atk/wi/archive.py`、
  `_atk/wi/archive_merge.py`、
  `_atk/wi/archive_writer.py`、
  `_atk/wi/attachments.py`、
  `_atk/wi/background_sync.py`、
  `_atk/wi/bulk_sync.py`、
  `_atk/wi/conflict_copy.py`、
  `_atk/wi/entry_merge.py`、
  `_atk/wi/filenames.py`、
  `_atk/wi/frontmatter.py`、
  `_atk/wi/legacy.py`、
  `_atk/wi/mutations/targets.py`、
  `_atk/wi/mutations/transition_preflight.py`、
  `_atk/wi/mutations/transitions.py`、
  `_atk/wi/restore.py`、
  `_atk/wi/sync.py`、
  `_atk/wi_save.py`、
  `_git/command.py`、
  `_git/environment.py`。
---

# private-notesのGit同期の総当たり試験

このスキルが扱う総当たり試験は、private-notesの同期を並行して動かしても、どの実行順序でも更新が失われないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/git_sync_interleaving_test.py`は、実際の`wi/sync.py`・`git_sync.py`と実Gitで、並行する実行主体の操作の順序をすべて列挙して性質を確かめる有界の総当たり試験である。
スレッドの停止・再開と順序の列挙は`pytilpack.modelcheck.ThreadExplorer`が担い、試験側はGit操作の分類と性質の判定を渡す。
主体と操作の再現は`agent-toolkit/agent_toolkit/_testing/git_sync_world_support.py`、性質と判定は同じ場所の`git_sync_judgment_support.py`にある。
変異の適用、反例の扱い、対象を変えた後の追従、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「総当たり試験の変異と記録」に従う。

## 実行

裏の同期（`wi/background_sync.py`のワーカーが、WIの操作とは別にリモートと受信・送信する処理）と一括操作で候補が変わっていないかの確認は、停止位置を固定した補助試験も動かす。
WIの保存は、子プロセスを途中で強制終了させてから、次の操作か裏の同期が未確定分を取り消し、コミット済みの変更と手編集を残すことも確かめる。
これらの補助試験は総当たり試験と併せて動かす。

```bash
uv run --frozen pytest -q -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/wi/{background_sync_test,background_sync_refused_test,bulk_sync_test}.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/{wi_save_test,wi/restore_test}.py
```

WIの保存は、次の位置で中断して復旧を確かめる。

- 本文の1件目の置換後、全件の書き込み後、`git add`後、`git commit`後、コミット後のインデックスの置換直前に強制終了させる。
  2件目の置換時に例外が出る場合と、全件の書き込み後に中断してから1件だけを手動でコミットする場合も確かめる。
- POSIXでは、実際の`git add`と`git commit`の実行中にそれぞれGitを一時停止し、親だけを強制終了させる。
  裏の同期がGitの生存中はロックを残し、Gitの終了後に書き残しを取り消すことを確かめる。
- 添付の削除では退避直後、差し替えでは新しい添付の書き込み後に強制終了させる。
  退避後に人が同じ名前で作ったファイルを残し、競合を解消してから退避した内容を戻せることも確かめる。

同期と一括操作の補助試験は、指定した停止位置に各主体が1回だけ更新する場合に限る。
別の停止位置、継続的な書き込み、プロセス停止、認証失敗、Windowsでの子プロセス起動順は列挙しない。
`atk serve`の定期の同期は、先端を照会し、変化があれば同じワーカーを始めるだけなので列挙しない。

```bash
cd <dotfilesのworktree> && uv run --frozen python scripts/interleaving_checks.py run --full git-sync --file git_sync_interleaving_test.py
```

- 反例を早く出すには、`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=first uv run --frozen pytest -s -n0 -p no:cacheprovider '<試験ファイル>::<試験名>[<シナリオ>]'`で1シナリオだけを直接起動する。
  `first`では、シナリオごとに、既知として登録していない性質の違反を初めて見つけた時点で止まる。
  既知かどうかは手順の列ではなく性質名で判定し、`_KNOWN_FINDINGS`に登録した性質の違反は数えて続ける（登録したら、反例と扱いを本書に書く）。
  変数がなければ、通常のテスト（`make test`、CIのpytest）はこの総当たり試験を省いて進み、このファイルだけの起動は収集0件の終了5になる。
  対象を変えた候補のCIは短く終わるシナリオだけを、毎日のAuditは全シナリオを動かす（`scripts/interleaving_checks.py`）。
- 全シナリオで約50分かかるため、通常のテストから外している。
  総当たり試験はホスト全体で1つずつ動くため、プロセスを分けて同時に起動しても速くならない。
- 出力はシナリオごとに、順序の数、所要時間、内容が衝突した順序の数、終了状態の分布である。
  失敗した時は、破れた性質と害、最初の反例（主体ごとの手順の列）を示す。
  競合のシナリオで内容が衝突した順序が1つもなければ、同じ項目を変えた時の性質を確かめていないためテストは失敗する。

## 対応と前提

- 共有ロックの保持者記録は、取得できなかった照会の診断に使う。
  記録はロックの取得・保持・解放の判断から独立している。
- 1手順は、`agent_toolkit._git.command._launch`を通る1回のGitの起動、`git_sync_lock._RepoLock.acquire`の最初の取得、1つの項目の書き換えである。
- 止める手順は、リモートへの操作（`ls-remote`、`fetch`、`push`）、複数の主体が使うクローンのロックの取得、そのクローンへのロックの外の操作である。
  共有しないクローンへの操作と、ロックの保持者のそのクローンへの操作は止めずに続けて実行する。
  配置の照会（`rev-parse --git-common-dir`・`--git-path`）と、構成を変更しないシナリオでのupstreamの有無や`core.sshCommand`の照会も停止の対象外とする。
  ロックの外の操作は、性質の違反として記録する。
- sleep set（入れ替えても結果が変わらない操作の順序を、既に探索した分として省く仕組み）は、別の資源への操作やリモートの読み取り同士の重複探索を省く。
  参照を変えなかった`push`は実行後に読み取りとして報告し、分岐点に戻るときの判定には実行前の操作種別を使う。
  等価と記された実行も最後まで進め、性質を判定して順序数に含める。
  ワーカーを含むときは、リモートへの操作と共有クローンへの操作を独立とせずに列挙する。
  フェッチが同期専用refへ書き、プッシュが通常の追跡refへ及ぶことがあるためである。
- 停止の上限を超えた主体の終了が確認できない場合は、主体名と手順の列を出力し、そのpytestプロセスで後続のシナリオを実行しない。
- 主体の更新は`wi/mutations/transitions.py`の状態遷移と同じ`Storage.mutation(push_pending=True)`、`wi_save.write`、`Mutation.commit`で行う。
  主体Cは`atk`を使わない別ホストで、取得・コミット・プッシュを1手順で行う。
  非同期のAは`wi_sync.local_save(True)`を使う。
  Wは同じクローンの`background_sync.run`を1回実行する。
  `atk serve`の`Operations`も`Storage(local_only=True)`で変更を確定する。
  明示同期も同じ取り込み・送り直し・排他の関数を使う。
- 対象の関数は次のとおりである。
  - `git_sync.py`の`repo_lock`、`pull`、`push_pending_commits`、`commit_and_push`、`ensure_not_rebasing`。
  - どの同期処理からも共通して上流の取り込みを担う`git_sync.integrate_upstream`と、送り直しを担う`git_sync.push_with_retry`。
  - 共有先と分かれた手元のコミットを載せ直す`notes_merge.replay`と、残すバージョンを選ぶ`wi/conflict_copy.py`の`choose`。
  - `wi_save.py`の`Journal`。
    ロックを最初に取った時の復旧、ファイルの書き込み前と`git add`前の控えの作成は、同じクローンの排他区間に含める。
  - `wi/sync.py`の`Storage.mutation`、`pull`、`push_pending_commits`。
  - `wi/filenames.py`の`next_seq`と`_first_seq`（新しいWIの連番）。
  - `wi/archive_merge.py`の`merge_month`（退避・再開と重なったWIと台帳の合成）、`wi/archive_writer.py`の`run`、`wi/restore.py`の`restored`（退避済みのWIの再開）。
  - `wi/entry_merge.py`の`merge`（両側で変わったWIの合成）と、`wi/attachments.py`の`Changes`（添付の保存）。
  - `wi/background_sync.py`の`run`、同期専用refへの受信、排他中の取り込み、確定したOIDの送信。
- 項目はWIのファイルと添付で、共有設定`atk-config.json`をキー単位で合成する処理（`config_shared_merge.py`）は列挙しない。
- 前提: Gitの1回の起動は、他の主体の起動が割り込まずに終わる1手順で、プッシュは参照を1回で更新する。
  参照のロックの競合による失敗、通信・認証の失敗と時間切れ、ロックの待機上限、操作の途中のプロセスの停止は範囲外とする。
  更新回数の上限を超える継続的な書き込みと、Windowsでのプロセス起動の違いも範囲外とする。
  後続の同期は他の主体が動かない状態で1回だけ行う。
  直前のプッシュの処理中にリモートが返す一時的な拒否はこの列挙に含めず、「プッシュの送り直しを範囲を限って確かめる試験」で確かめる。

## 性質と害、試験が働く証拠

試験ごとの性質と破れた時の害、変異の名前・ねらい・期待する違反は、次で出す。

```bash
uv run --frozen python scripts/run_interleaving_mutants.py --list --file git_sync_interleaving_test.py --file message_box_interleaving_test.py
```

`--list`と`--file`の代わりに変異の名前を渡すと、その変異を当てて検出を確かめる。

## シナリオ

シナリオは`_SCENARIOS`にある。
主体A・B・Dは`atk`の更新（DはAと同じクローンを使う3つ目の主体）、Cは別ホストのコミット、Wは裏の同期で、`x`・`y`・`z`はクローンの名前である。

次は列挙の範囲外で、対象の関数の試験が直接確かめる。

- 通信失敗の後に、排他を解放して待ち、次の操作なしに回復する処理。
- 合成する形としない形の一覧、両方の追記、経緯の合成。
- 残すバージョンの選び方（未読の返事、操作の承認、削除、同じ名前の添付、読めないファイル）と、成立しなかった操作の失敗。

`same-second-add`は、製品の`filenames.next_seq`で名前を決め、最初の連番を選ぶ乱数だけを、AとBで重ならない固定値へ差し替える。
乱数が重なった場合の競合は列挙しない。

上限は3主体とする。
ワーカーのないシナリオでは各更新主体が1回ずつ更新する。
ワーカーのシナリオでは2つの更新主体が各1回更新し、Wは受け取った更新を送受信する。
Wの起動1回の内側にある再試行は、製品コードの上限を使う。

## tellの共有の受付

`agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py`は、`message_box.post`・`message_box.claim`の順序を本書の総当たり試験と同じ枠組み（`scheduled_git`、`Run`）で列挙する。
2つの関数は、`atk wi process-loop tell`の伝言をprivate-notesの共有の受付で届ける。
送り手Tと2つのスーパーバイザーS1・S2は別々の複製を使い、各主体は1回ずつ操作する（Tは伝言か取り消しを1件書いてプッシュ、S1・S2は受付を1回取得して印をプッシュ）。
後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行う。
各スーパーバイザーは別の場所とし、製品の取り込み（`Inbox._claim_messages`）で項目にした伝言と、契約に残る指示（`kept`）を数える。
3回以上の取得、3つ以上のスーパーバイザー、印のプッシュの通信失敗、スーパーバイザーの状態保存の前の停止は列挙しない。

```bash
cd <dotfilesのworktree> && uv run --frozen python scripts/interleaving_checks.py run --full git-sync --file message_box_interleaving_test.py
```

送り手の照会（`tell --status`）は列挙しない。
待つ照会（`tell --status <ID> --wait <秒数>`）の契約は、`uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/loop/message_box_wait_test.py`の直接試験で確かめる。

- 照会は受付の取得と印の読み取りだけを行い、未送信のコミットのプッシュと旧形式の移行をしない。
- 上限まで未配達は、最後に終えた照会で確認できる履歴に印が無かったという意味である。
  上限で打ち切った照会と上限後に終えた照会は数えず、上限の時刻まで印が無いことは確かめない。
- 使用法の誤り（終了コード2）で返すのは、上限内に終えた照会で、手元の履歴を確かめられ、かつ作業ツリーから読んだ受付に伝言が無い時だけである。
  履歴を確かめられたとは、リモートがあれば手元がupstreamと一致し、リモートが無ければ手元が唯一の履歴であることを指す。
  履歴の上に伝言が無いこと自体は確かめない（未コミットの削除などは区別しない）。
- 同期の失敗、上限内に照会を終えられない時、リモートがあるのにupstreamが無いか未送信のコミットがある時、保存先を読めない時は、確認不能とする。

旧バージョンの印と混在する順序、後から動かし始める場所、終了待ちの場所の受け取りは列挙しない。

## プッシュの送り直しを範囲を限って確かめる試験

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、通常のプッシュと上流の状態を確かめてから送るプッシュの2通りで、プッシュの拒否からの回復を列挙する。
対象は、リモートが直前のプッシュの処理中に返す一時的な拒否と、リモートが手元のHEADを既に持つときの拒否である。
通常のテストに含まれる。
`git_sync.push_with_retry`とその呼び出し元を変えるときは、範囲・性質・負の対照・実行コマンドを`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`で読んで再実行する。

## 追従

- 反例の各行は、主体と、その主体が実行したGitのコマンドである。
  起こらない手順がある時に見直す試験の枠組みは、`_git_op`の分類、`atk_update`の流れ、前提である。
- 完了WIの退避は`wi/archive_writer.py`で共有済みの先端から別のインデックスで月単位のコミットを作り、通常のプッシュで先着を優先する。
  再開は`wi/restore.py`で現物と台帳を同じ状態遷移に含める。
  退避と再開の重なりは上のシナリオで列挙する。
  返信・追記・削除・再退避と重なる形、退避のプッシュの前後の割り込み、途中で終わった再開の引き継ぎ（`restore.save_interrupted`）は、対象の関数の試験が確かめる。
- 一括操作の取得・適用直前の受信、排他、候補が変わっていないことの確認は`wi/bulk_sync.py`、承認済みの状態遷移の確定は`wi/mutations/transitions.py`が担う。
  境界と実Gitの補助試験は`scripts/interleaving_checks.py`の`targets`に含める。
  既に受け取った候補を限定する処理や表示だけを変えたときは、一括CLIの試験で確かめる。
  `wi/bulk.py`で受信・確認・適用の順序を変える時や、`wi/mutations/transition_cli.py`で送信設定を渡す方法を変えるときは、同期境界の変更として検証する。
  一括の候補取得と適用直前の受信は`pull_remote`を使い、旧形式の移行も送信もしない。
- 過去の追従の記録は`docs/development/audit-records-interleavings.md`「.claude/skills/git-sync-interleavings/SKILL.md：追従：2026年12月1日〜14日」にある。
- Gitの起動、ロックの区間、リモートへの操作の追加と順序の変更は、`_launch`と`_RepoLock`を差し替える枠組みが自動で対象に含める。
  WIの状態遷移の流れ（`push_pending`の有無、コミットの単位）を変えたときは`atk_update`を合わせる。

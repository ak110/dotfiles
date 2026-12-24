---
name: git-sync-interleavings
user-invocable: false
description: >
  private-notesのGit同期のロック、pull、push、commit、分岐の合成、WIの適用直前の照合、
  `_atk/wi/mutations/targets.py`の保存順序、重なった変更の合成（`_atk/notes_merge.py`・`_atk/wi/conflict_copy.py`・`_atk/wi/entry_merge.py`・`_atk/wi/archive_merge.py`・`_atk/config_shared_merge.py`）、
  完了WIの退避（`_atk/wi/archive_writer.py`）と再開（`_atk/wi/restore.py`）、
  添付の保存（`_atk/wi/attachments.py`）、`_atk/wi/legacy.py`の旧形式の移行、
  `_atk/wi/filenames.py`の新しいWIの連番の決め方を変える時と、
  それらへ触れた変更を検査せずに取り込んだ後に、
  並行する複数の実行主体の全ての順序で更新が失われないかを確かめる時に起動する。
---

# private-notesのGit同期の網羅検査

このスキルが扱う網羅検査は、private-notesの同期を並行して動かしても、どの実行順序でも更新が失われないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/git_sync_interleaving_test.py`は、実際の`wi/sync.py`・`git_sync.py`と実Gitで、並行する実行主体の操作の順序をすべて列挙して性質を確かめる有界の網羅検査である。
スレッドの停止・再開と順序の列挙は `pytilpack.modelcheck.ThreadExplorer` が担い、この検査はGit操作の分類と性質の判定を渡す。
変異の適用、反例の扱い、対象を変えた後の追従、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「網羅検査の変異と記録」に従う。

## 実行

裏の同期（`wi/background_sync.py`のworkerが、WIの操作とは別にremoteと受信・送信する処理）の停止位置を固定した補助試験も行う。
一括操作の候補照合は、別cloneが候補の確認中に既存候補を編集して新着を送る順序を固定し、確認済みで変更のない候補だけが反映されることを確かめる。
いずれの試験も網羅検査を代用しない。

```bash
uv run --frozen pytest -q -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/wi/{background_sync_test,background_sync_refused_test,bulk_sync_test}.py
```

workerの最初の受信・送信を一時停止し、通信中に別の主体が作業ツリーのロックを取得できることを確かめる。
受信待ち中のローカルcommit、送信待ち中のローカルcommit、最初の受信後に別cloneが送る更新の有無を独立に振り、8通りすべてでローカルとremoteが最終的に一致し、作った更新が履歴または本文に残ることを確かめる。
同じinbox項目の着手を2つのcloneで同じ時刻に確定し、送信を競合させる試験では成功が1件だけであることを確かめる。
共有設定の初回作成が2つのcloneで競合する試験では、裏の同期が先着の共有設定と後発cloneの独立したWIを維持することを確かめる。
この列挙は、指定した停止位置に各主体が1回だけ更新する場合に限る。
別の停止位置、継続的な書き込み、プロセス停止、認証失敗、Windowsでの子プロセス起動順は列挙しない。

`background_sync_refused_test.py`は、裏の同期のpushをremoteが拒否した後の送り直し（参照のロック、上流の連続した前進、恒久的な拒否、一時的な通信障害による拒否）を確かめる。
`atk serve`の定期の同期は、先端を照会し、変化があれば同じworkerを始めるだけなので列挙しない。
照会・受信・取り込み・送信の途中でサービスが止まっても次の同期が人の操作なしで終わることは、`serve/periodic_sync_test.py`で確かめる。

```bash
cd <dotfilesのworktree> && uv run --frozen python scripts/interleaving_checks.py run --full git-sync --file git_sync_interleaving_test.py
```

- 反例を早く出すには、`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=first uv run --frozen pytest -s -n0 -p no:cacheprovider '<試験ファイル>::<試験名>[<シナリオ>]'`で1シナリオだけを直接起動する。
  `first`では、シナリオごとに、既知として登録していない性質の違反を初めて見つけた時点で止まる。
  既知かどうかは手順の列ではなく性質名で判定し、`_KNOWN_FINDINGS`に登録した性質の違反は数えて続ける。
  変数がなければ、通常のテスト（`make test`、CIのpytest）はこの検査を省いて進み、このファイルだけの起動は収集0件の終了5になる。
  対象を変えた候補のCIは短く終わるシナリオだけを、毎日のAuditは全シナリオを動かす（`scripts/interleaving_checks.py`）。
- 全シナリオで約50分かかるため、通常のテストから外している。
  網羅検査はホスト全体で1つずつ動くため、プロセスを分けて同時に起動しても速くならない。
- 出力はシナリオごとに、順序の数、所要時間、内容が衝突した順序の数、違反した性質、終了状態の分布、性質ごとの最初の反例（主体ごとの手順の列）である。
  競合のシナリオで内容が衝突した順序が1つもなければ、性質2を確かめていないためテストは失敗する。

## 対応と前提

- 共有ロックの保持者記録は、取得できなかった照会の診断に使う。
  記録はロックの取得・保持・解放の判断から独立している。
  定期キューへの伝達は、`periodic_commands_test.py`で実際のGitロックと`atk status --pull --json`を使って確かめる。
- 1手順は、`agent_toolkit._git.command._launch`を通る1回のGitの起動、`git_sync_lock._RepoLock.acquire`の最初の取得、1つの項目の書き換えである。
- 止める手順は、remoteへの操作（`ls-remote`、`fetch`、`push`）、複数の主体が使うcloneのロックの取得、そのcloneへのロックの外の操作である。
  共有しないcloneへの操作と、ロックの保持者のそのcloneへの操作は止めずに続けて実行する。
  配置の照会（`rev-parse --git-common-dir`・`--git-path`）と、構成を変更しないシナリオでのupstreamの有無や`core.sshCommand`の照会も停止の対象外とする。
  ロックの外の操作は性質「共有cloneの操作はロックの内側」の違反として記録する。
- sleep set（入れ替えても結果が変わらない操作の順序を、既に探索した分として省く仕組み）は、別の資源への操作やremoteの読み取り同士の重複探索を省く。
  参照を変えなかった`push`は実行後に読み取りとして報告し、分岐点に戻るときの判定には実行前の操作種別を使う。
  等価と記された実行も最後まで進め、性質を判定して順序数に含める。
  workerを含むときは、remoteへの操作と共有cloneへの操作を独立とせずに列挙する。
  fetchが同期専用refへ書き、pushが通常の追跡refへ及ぶことがあるためである。
- 停止の上限を超えた主体の終了が確認できない場合は、主体名と手順の列を出力し、そのpytestプロセスで後続のシナリオを実行しない。
- 主体の更新は`wi/mutations/transitions.py`の状態遷移と同じ`Storage.mutation(push_pending=True)`と`Mutation.commit`で行う。
  主体Cは`atk`を使わない別ホストで、取得・commit・pushを1手順で行う。
  非同期のAは`wi_sync.local_save(True)`を使う。
  Wは同じcloneの`background_sync.run`を1回実行する。
  `atk serve`の`Operations`も`Storage(local_only=True)`で変更を確定する。
  明示同期も同じ取り込み・送り直し・排他の関数を使う。
- 対象の関数は次のとおりである。
  - `git_sync.py`の`repo_lock`、`pull`、`push_pending_commits`、`commit_and_push`、`ensure_not_rebasing`。
  - 上流の取り込みを全ての経路で担う`git_sync.integrate_upstream`と、送り直しを担う`git_sync.push_with_retry`。
  - 共有先と分かれた手元のcommitを載せ直す`notes_merge.replay`と、残す版を選ぶ`wi/conflict_copy.py`の`choose`。
  - `wi/sync.py`の`Storage.mutation`、`pull`、`push_pending_commits`。
  - `wi/filenames.py`の`next_seq`と`_first_seq`（新しいWIの連番）。
  - `wi/archive_merge.py`の`merge_month`（退避・再開と重なったWIと台帳の合成）、`wi/archive_writer.py`の`run`、`wi/restore.py`の`restored`（退避済みのWIの再開）。
  - `wi/entry_merge.py`の`merge`（両側で変わったWIの合成）と、`wi/attachments.py`の`Changes`（添付の保存）。
  - `wi/background_sync.py`の`run`、同期専用refへの受信、排他中の取り込み、確定したOIDの送信。
- 項目はWIのファイルと添付で、共有設定`atk-config.json`をキー単位で合成する処理（`config_shared_merge.py`）は列挙しない。
  その合成は`config_shared_merge_test.py`が実Gitの順序を固定した試験で確かめる。
- 前提: Gitの1回の起動は、他の主体の起動が割り込まずに終わる1手順で、pushは参照を1回で更新する。
  参照のロックの競合による失敗、通信・認証の失敗と時間切れ、ロックの待機上限、操作の途中のプロセスの停止は範囲外とする。
  更新回数の上限を超える継続的な書き込みと、Windowsでのプロセス起動の違いも範囲外とする。
  後続の同期は他の主体が動かない状態で1回だけ行う。
  直前のpushの処理中にremoteが返す一時的な拒否はこの列挙に含めず、「pushの送り直しの有界検査」で確かめる。

## 性質と害

| 性質 | 破れたときの害 |
| --- | --- |
| 受理した更新を失わない（commitした更新は、後続の同期の後もremoteか自分のcloneのmainにある） | WIの状態遷移や結果がエラーも出ずに消える |
| 同期した操作が成功した更新はremoteにある。非同期操作の成功はローカルのcommitの受理を表す | 同期成功の報告を誤るか、ローカル保存が完了していない |
| 成功は受理を伴う、受理前の失敗は変更を残さない | 失敗した操作の書きかけが作業ツリーに残り、後の操作のcommitへ混ざる |
| 競合がない操作は成功する（失敗は、他の主体が操作の間にremoteを変えた場合に限る） | 競合のないWIの操作が失敗し、処理が止まるかやり直しになる（常に失敗する変更は、更新を失わない性質だけでは検出されない） |
| 性質1（後続の同期の後）: 別々の項目の更新は、受理したものが次の同期ですべてremoteに届く | 未pushのcommitが残り続ける |
| 性質1（操作の終了時）: 2つの更新と別ホストのcommitが、両方の操作の終了時にすべてremoteにある。非同期の更新は終了時のremote到達を求めない | 更新が他のホストへ届くのが次の操作まで遅れるか、操作をやり直す必要がある |
| 途中の状態を残さない: 操作の終了時に、どのcloneもrebaseの途中でなく、未保存の変更もない | そのホストの全てのWIの保存と送信が、人が直すまで止まる |
| 追加したWIは示した名前で残る（`same-second-add`。後続の同期の後、remoteの同じ名前に追加した本文がある） | 2つのホストが同じ秒に追加したWIが同名になり、片方のWIの本文が写しへ移って一覧から見えなくなる |
| 再開した項目は元のパスだけにある（`archive-reopen`・`reopen-two-archived`・`attach-reopen`。後続の同期の後、remoteの先端で、再開した項目は元のパスだけに、ほかの項目は元のパスか台帳の一方だけにある） | 再開か返信が退避に戻される、WIが消える、または二重に見えて一覧がエラーになる |
| 添付は共有先の先端に残る（`attach-reopen`。後続の同期の後） | 添付が、エラーも出ずに両方のホストから消える |
| 停止: すべての主体がロック待ちで止まった状態に至らず、各主体が停止の上限内に終わる（`_schedules`のdeadlockの判定と停止の上限） | WIの操作と同期が止まり、後続の操作も同じロックを待ち続ける |
| 性質2（合成した時は両方の更新が残る）: 状態の変更と、期限の設定と追記を、2つの主体が同じ項目へ互いの更新を見ずに行った順序では、止まらずに、remoteの先端の項目が両方の更新を持つ | 片方のホストの着手か追記が、エラーも出ずに消える。無関係なWIの操作まで止まる |
| 性質2（重なった時は両方の版が残る）: 2つの主体が同じ項目を互いの更新を見ずに、合成できない形で変えた順序（それぞれのcommitの親に相手の更新がない）では、後続の同期の後、共有先の先端に両方の版がある | 先の更新か後の更新が、通知なく消える。更新は履歴に残るため、受理した更新を失わない性質では検出されない |
| 性質2（見ていない変更を採用済みにしない）: 上の順序で片方が採用なら、共有先の項目は採用済みにならない | 誰も読んでいない追記か添付が、処理済みに見える |
| 成立しなかった変更を成功と返さない: 自分の版が写しだけにある時、その操作は成功で終わらない | 採用や引き渡しが済んだと誤り、次の操作（公開、枝の削除）へ進む |
| 重なっていない変更の写しを作らない: 別々の項目の更新と、合成できる更新では、共有先に写しがない | 要らない確認待ちが付き、そのWIの採用が断られる |

## シナリオ

主体A・B・Dは`atk`の更新（DはAと同じcloneを使う3つ目の主体）、Cは別ホストのcommitで、`x`・`y`・`z`はcloneの名前である。

| シナリオ（テストのID） | 主体と項目 |
| --- | --- |
| `separate-clones` | A@x項目1、B@y項目2、C@z項目3 |
| `shared-clone` | A@x項目1、B@x項目2、C@z項目3 |
| `conflict` | A@x項目1、B@y項目1、C@z項目3。重なった順序では、片方の版が写しに残る |
| `conflict-shared-clone` | A@x項目1、B@y項目1、D@x項目4。同上 |
| `worker-external` | A@x項目1、W@x、C@z項目2（AとCは更新各1回、Wは裏の同期を1回起動） |
| `worker-conflict` | A@x項目1、W@x、B@y項目1（AとBは更新各1回、Wは裏の同期を1回起動） |
| `attach-separate-clones` | A@xが項目1へ、B@yが項目2へ添付 |
| `merge` | A@xが項目1の状態を変え、B@yが項目1に期限と追記を足す |
| `worker-merge` | A@xが項目1に期限と追記を足してWが送り、B@yが項目1の状態を変える |
| `same-second-add` | A@xとB@yが同じ秒に新しいWIを追加し、Wが裏の同期で送る |
| `archive-reopen` | A@xが項目1を再開し、B@yが項目1と2を退避して、Wが裏の同期で送る |
| `reopen-two-archived` | 退避済みの項目1をA@x、項目2をB@yが再開し、Wが裏の同期で送る |
| `adopt-append` | A@xが項目1へ追記してWが送り、B@yが項目1を採用する |
| `adopt-attach` | A@xが項目1へ添付し、B@yが項目1を採用する |
| `attach-reopen` | 退避済みの項目1へA@xが添付し、B@yが項目1を再開する |

通信失敗はこの列挙の範囲外で、排他を解放して待ち、次の操作なしに回復する経路は`background_sync_test.py`で確かめる。

合成する形としない形の一覧、両方の追記、経緯の合成は`wi/entry_merge_test.py`で確かめる。
残す版の選び方（未読の返事、操作の承認、削除、同じ名前の添付、読めないファイル）と、成立しなかった操作の失敗は、順序を固定した実Gitの`notes_merge_test.py`で確かめる。
`same-second-add`は、製品の`filenames.next_seq`で名前を決め、最初の連番を選ぶ乱数だけを、AとBで重ならない固定値へ差し替える。
乱数が重なった場合の競合は列挙しない。

上限は3主体とする。
workerのないシナリオでは各更新主体が1回ずつ更新する。
workerのシナリオでは2つの更新主体が各1回更新し、Wは受け取った更新を送受信する。
Wの起動1回の内側にある再試行は、製品コードの上限を使う。

## 既知の反例

`_KNOWN_FINDINGS`へ性質の違反を登録した時だけ、反例と扱いをここに書く。

## tellの共有の受付

`agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py`は、`message_box.post`・`message_box.claim`の順序を本書の網羅検査と同じ枠組み（`scheduled_git`、`_Run`）で列挙する。
2つの関数は、`atk wi process-loop tell`の伝言をprivate-notesの共有の受付で届ける。
送り手Tと2つのスーパーバイザーS1・S2は別々の複製を使い、各主体は1回ずつ操作する（Tは伝言か取り消しを1件書いてpush、S1・S2は受付を1回取得して印をpush）。
後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行う。
各スーパーバイザーは別の場所とし、製品の取り込み（`Inbox._claim_messages`）で項目にした伝言と、契約に残る指示（`kept`）を数える。
3回以上の取得、3つ以上のスーパーバイザー、印のpushの通信失敗、スーパーバイザーの状態保存の前の停止は列挙しない（停止は`supervisor_delivery_test.py`の単体試験で確かめる）。

```bash
cd <dotfilesのworktree> && uv run --frozen python scripts/interleaving_checks.py run --full git-sync --file message_box_interleaving_test.py
```

| 性質 | 破れたときの害 |
| --- | --- |
| 伝言を失わない（後続の取得の後にremoteにある） | `/intervene`の依頼がどのオーケストレーターにも届かない |
| 印の順序はすべての複製で同じ | ホストごとに配達者の判定が分かれ、二重配達か未配達になる |
| 1回限りの伝言は1つのスーパーバイザーからだけ届き、宛先があればその場所に限る | 同じ依頼が2つのオーケストレーターへ届くか、どこにも届かない |
| 1回限りの伝言の取り消しの知らせは、伝言を受け取ったスーパーバイザーへ1回だけ届く。届く前に取り下げた伝言には出さない | 依頼を進めている場所へ取り消しが伝わらない |
| 続けて守る指示は、取り消しと置き換えの後の有効な指示だけが、全部の場所の契約に残る。同じ伝言は同じ場所へ2回届かない | 指示が片方の場所にしか効かないか、取り消した指示に従い続ける |

送り手の照会（`tell --status`）は列挙しない。
待つ照会（`tell --status <ID> --wait <秒数>`）の契約は、`uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/loop/message_box_wait_test.py`の直接試験で確かめる。

- 照会は受付の取得と印の読み取りだけを行い、未送信のcommitのpushと旧形式の移行をしない。
- 上限まで未配達は、最後に終えた照会で確認できる履歴に印が無かったという意味である。
  上限で打ち切った照会と上限後に終えた照会は数えず、上限の時刻まで印が無いことは確かめない。
- 使用法の誤り（終了コード2）で返すのは、上限内に終えた照会で、手元の履歴を確かめられ、かつ作業ツリーから読んだ受付に伝言が無い時だけである。
  履歴を確かめられたとは、remoteがあれば手元がupstreamと一致し、remoteが無ければ手元が唯一の履歴であることを指す。
  履歴の上の不在そのものは検査しない（未commitの削除などは区別しない）。
- 同期の失敗、上限内に照会を終えられない時、remoteがあるのにupstreamが無いか未送信のcommitがある時、保存先を読めない時は、確認不能とする。

シナリオは次の6つで、宛先と続けて守る指示を含む。

- `tell-two-supervisors`、`release-two-supervisors`
- `addressed-two-supervisors`（S2だけを宛先にした伝言）
- `keep-two-supervisors`（続けて守る指示）、`release-kept-two-supervisors`（先に置いた続けて守る指示の取り消し）、`replace-kept-two-supervisors`（同じく置き換え）

旧版の印と混在する順序、後から動かし始める場所は列挙せず、`message_box_test.py`の直接試験で確かめる。

列挙する場所はどれも終了待ちでなく、終了待ちの場所の受け取りは`agent-toolkit/agent_toolkit/_atk/loop/supervisor_drain_test.py`で直接確かめる。

## pushの送り直しの有界検査

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、通常の経路と上流の照合付きの経路で、pushの拒否からの回復を列挙する。
対象は、remoteが直前のpushの処理中に返す一時的な拒否と、remoteが手元のHEADを既に持つときの拒否である。
通常のテストに含まれる。
`git_sync.push_with_retry`とその呼び出し元を変えるときは、範囲・性質・負の対照・実行コマンドを`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`で読んで再実行する。

## 検査が働く証拠

通常の範囲（変数なし）は全シナリオが`skip`のため、本書「実行」の`first`の起動で1シナリオだけを実行する。
`follower-by-own-mark`だけは、ほかより長くかかる。

次の一覧のうち、`reopened-stays-archived`までの8つは変数`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT`へ指定する。
`last-mark-wins`・`kept-to-one-place`・`follower-by-own-mark`は変数`AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT`へ名前を指定して当てる。

- `overlap-drops-copy`: `notes_merge._Merge._keep_copy`を、写しを残さない版へ差し替える。
  `adopt-append`で性質2（重なった時は両方の版が残る）が破れる。
- `settle-ignores-attachment`: `notes_merge._Merge._settles`を、採用と添付の重なりを見ない版へ差し替える。
  `adopt-attach`で性質2（見ていない変更を採用済みにしない）が破れる。
- `unlocked-worker-tracking`: 裏の同期の受信時に排他の外で追跡refを読む。
  `worker-external`で性質「共有cloneの操作はロックの内側」が破れる。
- `merge-takes-local`: `entry_merge.merge`を、手元の内容をそのまま返す版へ差し替える。
  `merge`で性質2（合成した時は両方の更新が残る）が破れる。
- `shared-attachment-total`: 添付の保存のたびに、全WIで1つのファイルも書き換える。
  `attach-separate-clones`で性質「重なっていない変更の写しを作らない」が破れる。
- `first-seq-always-one`: `filenames._first_seq`が常に1を返す、修正前の決め方にする。
  期待する失敗は、`same-second-add`で同名の追加が競合し、性質「追加したWIは示した名前で残る」が破れることである。
- `archive-ignored`: `notes_merge._Merge._archived_months`を、台帳の変更を見ない版へ差し替える。
  期待する失敗は、`archive-reopen`で再開した項目がファイルと台帳の両方に残り、性質「再開した項目は元のパスだけにある」が破れることである。
- `reopened-stays-archived`: `archive_merge.merge_month`を、合成した後も共有先の台帳をそのまま残す版へ差し替える。
  `archive-reopen`で同じ性質が破れる。
- `last-mark-wins`: `message_box.git_command`を、印の`git log`から`--reverse`を除く版へ差し替え、`message_box.read_marks`が印を逆の順に並べ、最後に現れた印を有効とするようにする。
  期待する失敗は、`tell-two-supervisors`の9通りのうち2通りで、本書「tellの共有の受付」の性質「1回限りの伝言は1つのスーパーバイザーからだけ届く」が破れる（同じ伝言が2回届く）ことである。
- `kept-to-one-place`: `message_box.View.broadcast`を常に偽にし、続けて守る指示も最初の印の1か所だけへ届ける。
  期待する失敗は、`keep-two-supervisors`で片方の場所の契約に指示が残らないことである。
- `follower-by-own-mark`: `message_box.View.settled`が、取り消しの対象を受け取った場所を見ずに、取り消し自身の最初の印で届ける場所を決める。
  期待する失敗は、`release-two-supervisors`で、伝言を受け取った場所と取り消しの知らせが届く場所が食い違うことである。

## 追従

- 反例の各行は、主体と、その主体が実行したGitのコマンドである。
  起こらない手順がある時に疑う検査の枠組みは、`_git_op`の分類、`_atk_update`の流れ、前提である。
- 完了WIの退避は`wi/archive_writer.py`で共有済みの先端から別のindexで月単位のcommitを作り、通常のpushで先着を優先する。
  再開は`wi/restore.py`で現物と台帳を同じ状態遷移に含める。
  退避と再開の重なりは上のシナリオで列挙し、返信・追記・削除・再退避と重なる形は、順序を固定した実Gitの`wi/archive_merge_test.py`で確かめる。
  退避のpushの前後の割り込みは`wi/archive_writer_test.py`で確かめる。
  途中で終わった再開の引き継ぎ（`restore.save_interrupted`）は`wi/restore_test.py`で確かめる。
- 一括操作の取得・適用直前の受信、排他と候補の同一性照合は`wi/bulk_sync.py`、承認済みの状態遷移の確定は`wi/mutations/transitions.py`が担う。
  境界と実Gitの補助試験は`scripts/interleaving_checks.py`の`targets`に含める。
  既に受け取った候補を限定する処理や表示だけを変えたときは、一括CLIの試験で確かめる。
  `wi/bulk.py`で受信・確認・適用の順序を変える時や、`wi/mutations/transition_cli.py`で送信設定を渡す方法を変えるときは、同期境界の変更として検証する。
  一括の候補取得と適用直前の受信は`pull_remote`を使い、旧形式の移行も送信もしない。
- 過去の追従の記録は`docs/development/audit-records-interleavings.md`「.claude/skills/git-sync-interleavings/SKILL.md：追従：2026年12月1日〜14日」にある。
- Gitの起動、ロックの区間、remoteへの操作の追加と順序の変更は、`_launch`と`_RepoLock`を差し替える枠組みが自動で対象に含める。
  WIの状態遷移の流れ（`push_pending`の有無、commitの単位）を変えたときは`_atk_update`を合わせる。

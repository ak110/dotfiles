---
verified-digest: 5b962b7871b4b35d2cb065769022088637345cbe9a1d059b1f919737ea6c1ff9
name: git-sync-interleavings
user-invocable: false
description: >
  private-notesのGit同期のロック、pull、push、commit、分岐とrebase、WIの適用直前の照合を変える時と、
  それらへ触れた変更を検査せずに統合した後に、
  並行する複数の実行主体の全ての順序で更新が失われないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/git_sync.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_lock.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_diagnostics.py
  - agent-toolkit/agent_toolkit/_atk/wi/sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/background_sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/background_sync_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/bulk_sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/bulk_sync_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/mutations/transitions.py
  - agent-toolkit/agent_toolkit/_atk/wi/mutations/transition_preflight.py
  - agent-toolkit/agent_toolkit/_git/command.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_interleaving_test.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py
  - agent-toolkit/agent_toolkit/_atk/loop/message_box.py
  - agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py
---

# private-notesのGit同期の網羅検査

このスキルが扱う網羅検査は、private-notesの同期を並行して動かしても、どの実行順序でも更新が失われないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/git_sync_interleaving_test.py`は、実際の`wi/sync.py`・`git_sync.py`と実Gitで、並行する実行主体の操作の順序をすべて列挙して性質を確かめる有界の網羅検査である。
スレッドの停止・再開と順序の列挙は `pytilpack.modelcheck.ThreadExplorer` が担い、この検査はGit操作の分類と性質の判定を渡す。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

裏の同期（`wi/background_sync.py`のworkerが、WIの操作とは別にremoteと受信・送信する処理）の停止位置を固定した補助試験も行う。
一括操作の候補照合は、別cloneが候補の確認中に既存候補を編集して新着を送る順序を固定し、確認済みで変更のない候補だけが反映されることを確かめる。
いずれの試験も網羅検査を代用しない。

```bash
uv run --frozen pytest -q -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/wi/{background_sync_test,bulk_sync_test}.py
```

workerの最初の受信・送信を一時停止し、通信中に別の主体が作業ツリーのロックを取得できることを確かめる。
受信待ち中のローカルcommit、送信待ち中のローカルcommit、最初の受信後に別cloneが送る更新の有無を独立に振り、8通りすべてでローカルとremoteが最終的に一致し、作った更新が履歴または本文に残ることを確かめる。
同じinbox項目の着手を2つのcloneで同じ時刻に確定し、送信を競合させる試験では成功が1件だけであることを確かめる。
共有設定の初回作成が2つのcloneで競合する試験では、裏の同期が先着の共有設定と後発cloneの独立したWIを維持し、rebaseの途中状態を残さないことを確かめる。
この列挙は、指定した停止位置に各主体が1回だけ更新する場合に限る。
別の停止位置、継続的な書き込み、プロセス停止、認証失敗、Windowsでの子プロセス起動順は列挙しない。

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/git_sync_interleaving_test.py
```

- 値を`first`にすると、シナリオごとに、既知として登録していない性質の違反を初めて見つけた時点で止まる。
  既知かどうかは手順の列ではなく性質名で判定し、`_KNOWN_FINDINGS`に登録した性質の違反は数えて続ける。
  変数がなければすべて`skip`になり、通常のテスト（`make test`、CI）はこの検査を省いて進む。
- 所要時間は4シナリオの合計で約13分（2026年11月19日、Linux、1つのプロセス）で、実Gitの境界を使うテストの改善判断値（2秒）を大きく超えるため通常のテストから外した。
  改善判断値は、超えたら改善を検討する所要時間で、`.claude/skills/develop-dotfiles/SKILL.md`「テストとCIの所要基準」が定める。
  シナリオを2つのプロセスへ分けて同時に起動すると、実時間は約8分になる。
  共有の実行枠を長く占有しないよう`pytest_plugin`を読み込まず、テストの隔離は`agent-toolkit/conftest.py`が与える。
- 環境変数で実行される重いシナリオは、試験ファイルの指定（`agent-toolkit/agent_toolkit/_testing/exhaustive_marks.py`）で試験全体の打ち切りを外し、CPU上限を列挙の量に見合う値へ上げる。
  ホストの負荷で所要が延びても、上のコマンドとプロジェクトの既定の起動（`uv run --frozen pytest -n0 <試験ファイル>`に環境変数を付ける形）のどちらでも打ち切りで落ちない。
  ハングは手順ごとの上限（`step_timeout`、60秒）で検出する。
- 出力はシナリオごとに、順序の数、所要時間、内容が衝突した順序の数、違反した性質、終了状態の分布、性質ごとの最初の反例（主体ごとの手順の列）である。
  競合のシナリオで内容が衝突した順序が1つもなければ、性質2を確かめていないためテストは失敗する。

## 対応と前提

- 1手順は、`agent_toolkit._git.command._launch`を通る1回のGitの起動、`git_sync_lock._RepoLock.acquire`の最初の取得、1つの項目の書き換えである。
- 止める手順は、remoteへの操作（`fetch`、`push`）、複数の主体が使うcloneのロックの取得、そのcloneへのロックの外の操作である。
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
  `atk serve`は`Operations`が`Storage(local_only=True)`で変更を確定し、定期同期も同じ`background_sync.run`へ進む。
  待ち時間の違いは範囲外なので、別の主体として重ねて数えない。
  明示同期も同じGit同期と排他の関数を使う。
- 対象の関数は次のとおりである。
  - `git_sync.py`の`repo_lock`、`pull`、`push_pending_commits`、`commit_and_push`、`_recover_matching_tree_divergence`、`_recover_redundant_divergence`、`ensure_not_rebasing`。
  - `git_sync.py`のrebaseを担う`_rebase_onto_upstream`と`continue_shared_settings_rebase`。
  - `wi/sync.py`の`Storage.mutation`、`pull`、`push_pending_commits`、`_redundant_terminal_divergence`。
  - `wi/background_sync.py`の`run`、同期専用refへの受信、排他中の統合、確定したOIDの送信。
- 項目はWIのファイルで、共有設定`atk-config.json`の競合をキー単位で合成する処理（`config_shared_merge.py`）は列挙しない。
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
| 性質2: rebaseの途中で止まったcloneでは、pullとpushが`RebaseInProgressError`で拒否し、HEADと本文を変えない。止まったことを操作が失敗として返す | 競合の解消前の上書きで、ローカルかremoteのcommitの内容が消える |
| 停止: すべての主体がロック待ちで止まった状態に至らず、各主体が停止の上限内に終わる（`_schedules`のdeadlockの判定と停止の上限） | WIの操作と同期が止まり、後続の操作も同じロックを待ち続ける |
| 性質2（内容の衝突で止まる）: 2つの主体が同じ項目を互いの更新を見ずに書き換えた順序（両方の更新のcommitの親で項目が変更前の本文）では、後続の同期の後に、片方のcloneが競合を保った（`git ls-files --unmerged`に項目がある）rebaseの途中で止まる | 後から統合する側が競合を自動で解決し、先の更新をremoteの先端で通知なく上書きする。先の更新は履歴に残るため、受理した更新を失わない性質では検出されない |

## シナリオと結果

2026年11月19日の結果（同期したcommitで実行）。
主体A・B・Dは`atk`の更新（DはAと同じcloneを使う3つ目の主体）、Cは別ホストのcommitで、`x`・`y`・`z`はcloneの名前である。

| シナリオ（テストのID） | 主体と項目 | 順序 | 所要時間 | 結果 |
| --- | --- | ---: | ---: | --- |
| `separate-clones` | A@x項目1、B@y項目2、C@z項目3 | 403 | 337秒 | 2026年12月8日より前は性質1（操作の終了時）だけ98通りで違反（既知の反例）。同日以降は違反なし（本書「既知の反例」）。他の性質はすべて成立 |
| `shared-clone` | A@x項目1、B@x項目2、C@z項目3 | 17 | 8秒 | すべて成立 |
| `conflict` | A@x項目1、B@y項目1、C@z項目3 | 395 | 351秒 | すべて成立。内容が衝突した240通りのすべてで競合を保って止まり、うち180通りは操作の終了時にrebaseの途中で、性質2の拒否を確かめた |
| `conflict-shared-clone` | A@x項目1、B@y項目1、D@x項目4 | 199 | 94秒 | すべて成立。内容が衝突した94通りのすべてで競合を保って止まり、うち78通りは操作の終了時にrebaseの途中で、4通りでDが`RebaseInProgressError`で拒否された |

2026年11月25日に裏の同期を加えたシナリオを、Linuxで2プロセスに分けて全順序を実行した。
両方で性質は成立した。
2件の同時実行にかかった時間は225秒だった。

| シナリオ（テストのID） | 主体 | 各主体の操作の上限 |
| --- | --- | --- |
| `worker-external` | A@x項目1、W@x、C@z項目2 | AとCは更新各1回、Wは裏の同期を1回起動 |
| `worker-conflict` | A@x項目1、W@x、B@y項目1 | AとBは更新各1回、Wは裏の同期を1回起動 |

2026年12月2日は、裏の同期が通信失敗時に排他を解放して待ち、Gitの通信を再試行する変更を加えた。
circe（Linux）で上の6シナリオを完走し、それぞれ403・17・395・199・38・587通りの順序を調べた。
`separate-clones`の既知の反例だけが残り、他の性質は成立した。
通信失敗そのものはこの列挙の範囲外で、排他を解放して待ち、次の操作なしに回復する経路は`background_sync_test.py`で確かめる。

上限は3主体とする。
従来のシナリオでは各更新主体が1回ずつ更新する。
workerのシナリオでは2つの更新主体が各1回更新し、Wは受け取った更新を送受信する。
Wの起動1回の内側にある再試行は、製品コードの上限を使う。
既存の`git_sync_property_test.py`は1つのプロセスの操作列だけを扱い、並行する主体の順序はこの検査が初めて扱う。
その性質試験の負の対照（置換位置と期待する失敗）と所要の記録は、`docs/development/audit-records-languages.md`にある。
見出しは「agent-basics/skills/formal-verification/references/build-check.md：操作列と独立モデルの例：2026年12月6日」である。

## 既知の反例

現在登録している既知の反例はない（`_KNOWN_FINDINGS`は空）。
2026年12月8日まで、`separate-clones`の性質1（操作の終了時）を98通りの既知の反例として`xfail(strict=True)`で記録していた。
別ホストのpushが自分の取り込みと再送の間に入ると、再送の後に上流が再び進み、取り込みを1回に限っていた`_retry_push`が失敗を返していた（受理前の失敗30通り、受理後の未push68通り）。
上流が進むたびに回数と期限の内側で取り込む形（WI 20261208-051836-004）へ改めた後、`separate-clones`の403通りで違反はなく、xfailを外した。

## tellの共有の受付

`agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py`は、`message_box.post`・`message_box.claim`の順序を本書の網羅検査と同じ枠組み（`scheduled_git`、`_Run`）で列挙する。
2つの関数は、`atk wi process-loop tell`の伝言をprivate-notesの共有の受付で届ける。
送り手Tと2つのスーパーバイザーS1・S2は別々の複製を使い、各主体は1回ずつ操作する（Tは伝言か取り消しを1件書いてpush、S1・S2は受付を1回取得して印をpush）。
後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行い、スーパーバイザーの取り込みと同じ規則（push済みと確かめた履歴で自分の配達の印が最初）で届けた伝言を数える。
3回以上の取得、3つ以上のスーパーバイザー、印のpushの通信失敗、スーパーバイザーの状態保存の前の停止は列挙しない（停止は`supervisor_delivery_test.py`の単体試験で確かめる）。

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py
```

| 性質 | 破れたときの害 |
| --- | --- |
| 伝言を失わない（後続の取得の後にremoteにある） | `/intervene`の依頼がどのオーケストレーターにも届かない |
| 最初の印はすべての複製で同じ | ホストごとに配達者の判定が分かれ、二重配達か未配達になる |
| 取り下げの印が最初でない伝言は1つのスーパーバイザーからだけ届く | 同じ依頼が2つのオーケストレーターへ届くか、どこにも届かない |
| 取り下げの印が最初の伝言はどこからも届かない | 取り消した依頼が担当へ伝わる |

2026年12月8日（Linux、Git 2.47.3、負荷平均約20の共有ホスト）に、`tell-two-supervisors`（伝言1件、9通り、10秒）と`release-two-supervisors`（先に置いた未配達の伝言の取り消し、98通り、196秒）を実行し、どちらも違反はなかった。
`first_marks`の`git log`から`--reverse`を外し、最後に現れた印を有効とする変異では、`tell-two-supervisors`の9通りのうち2通りで同じ伝言が2回届いた（worktreeには適用せず、戻した後に元の結果へ戻ることを確かめた）。
この網羅検査は`post`と`claim`を列挙し、送り手の照会（`--status`）は列挙しない。
待つ照会（`tell --status <ID> --wait <秒数>`）では、`message_box.observe`が1回の照会で受付を取得して印を読む（未送信のcommitのpushと旧形式の移行をしない）。
CLIの`_tell_wait`がその照会を繰り返し、結果を4つ（配達の印あり・上限まで未配達・取り下げ・確認不能）に分ける。
上限まで未配達は、最後に終えた照会で確認できる履歴に印が無かったという意味で、上限の時刻まで印が無いことは確かめない（上限で打ち切った照会と上限後に終えた照会は数えない）。
使用法の誤り（終了コード2）で返すのは、上限内に終えた照会で次の2つがそろった時だけで、4つの結果に含めない。
1つは手元の履歴を確かめられたこと（`message_box.observe`の`confirmed`。remoteがあれば手元がupstreamと一致し、remoteが無ければ手元が唯一の履歴）、もう1つはその照会が作業ツリーから読んだ受付に伝言が無いことである。
履歴の上の不在そのものは検査しない（未commitの削除などは区別しない）。
同じIDでも、同期の失敗、上限内に照会を終えられない時、remoteがあるのにupstreamが無いか未送信のcommitがある時、保存先を読めない時は確認不能とする。
これらと取得の性質は`uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/loop/message_box_wait_test.py`の直接試験で確かめる。
2026年12月11日（Linux）に、`message_box.status`から待つ照会を分けた変更で、上の2シナリオ（9通り・98通り）を実行し、違反は無かった。
同じ日に、送信を従来の取得へ戻し、待つ照会の入口を保存先の解決だけ（`wi_sync.existing_environment`）にした変更の後に、同期の網羅検査の7項目と伝言の2シナリオを再実行し、どれも違反は無かった。
同じ日に、この変更へdevelopの`0228c0f7d9`を取り込んだ後にも、同期の網羅検査の7項目と伝言の2シナリオを再実行し、どれも違反は無かった。
7項目は`test_every_interleaving_keeps_sync_contract`の6シナリオと`test_separate_clones_publish_every_update_by_operation_end`である。
網羅検査は配達側の回帰の確認であり、待つ照会の契約は上の直接試験で確かめる。

## pushの送り直しの有界検査

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、通常の経路と上流の照合付きの経路で、pushの拒否からの回復を列挙する。
対象は、remoteが直前のpushの処理中に返す一時的な拒否と、remoteが手元のHEADを既に持つときの拒否である。
通常のテストに含まれる。
`git_sync.push_with_retry`とその呼び出し元を変えるときは、範囲・性質・負の対照・実行コマンドを`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`で読んで再実行する。

## 欠陥と検証の誤りの区別

反例の各行は、主体と、その主体が実行したGitのコマンドである。
各行を実際のコードの分岐で起こりうるかを確かめ、起こらない行があれば検査の枠組み（`_git_op`の分類、`_atk_update`の流れ、前提）の誤りとして直す。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
性質の判定は`_judge`と`_follow_up`にあり、性質を変えるのは意図した契約の変更の根拠（テストまたはcommitの説明）がある場合だけにする。

## 追従

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  本リポジトリでは、pyfltrの`ci`と`fast`のサブコマンド（`--review-static`、統合時の検証、CI、`make format`）が全スキルの記録を検査する。
  commit時は`verification-records`のhookが変更に当たるスキルの記録だけを検査し、`pyfltr run --commands=fast`は照合しない。
  確かめた後にだけ、`uv run --frozen pyfltr verification-sync --update .claude/skills/git-sync-interleavings/SKILL.md`で記録を進める。
- 一括操作の取得・適用直前の受信、排他と候補の同一性照合は`wi/bulk_sync.py`、承認済みの状態遷移の確定は`wi/mutations/transitions.py`が担う。
  境界と実Gitの補助試験は`verifies`の対象に含める。
  既に受け取った候補を限定する処理や表示だけを変えたときは、一括CLIの試験で確かめる。
  `wi/bulk.py`で受信・確認・適用の順序を変える時や、`wi/mutations/transition_cli.py`で送信設定を渡す方法を変えるときは、同期境界の変更として検証する。
  一括の候補取得と適用直前の受信は`pull_remote`を使い、旧形式の移行も送信もしない。
- Gitの起動、ロックの区間、remoteへの操作の追加と順序の変更は、`_launch`と`_RepoLock`を差し替える枠組みが自動で対象に含める。
  WIの状態遷移の流れ（`push_pending`の有無、commitの単位）を変えたときは`_atk_update`を合わせる。
- 検査が働くことは、`git_sync.py`の一時的な複製へ次の変異を適用し、`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=first`で確かめた。
  複製は`PYTHONPATH`で開発環境の`agent_toolkit`より先に読ませ、worktreeの`git_sync.py`はそのまま保つ。
  - `_recover_redundant_divergence`の冗長性の確認を削る: `shared-clone`の2通り目で、成功を返したBの更新が失われた。
  - `_push_pending_commits_impl`の`fetch`を祖先関係の判定の後へ移す: `shared-clone`の2通り目で性質1（操作の終了時）が破れた。
  - `_pull_impl`と`_push_pending_commits_impl`の`ensure_not_rebasing`を削る: `conflict-shared-clone`の35通り目で性質2が破れた。
  - `_pull_impl`と`_push_pending_commits_impl`の`rebase @{u}`を`rebase -Xtheirs @{u}`にする: `conflict`の10通り目と`conflict-shared-clone`の35通り目で性質2（内容の衝突で止まる）が破れた。
    この性質を加える前の検査は、この変異でも`conflict`の403通りすべてで違反なしと判定した。
    この変異は複製の代わりに、読み込んだ`git_sync`の2つの関数だけを変異後の定義へ差し替えるpytestのプラグインで適用した。
  - 変異を戻した複製は、worktreeと同じ内容であることを`diff`で確かめ、`shared-clone`で元の結果（17通り、違反なし）へ戻った。
- 2026年12月1日に、共有設定の合成を加えた`git_sync.py`・`background_sync.py`で全シナリオを実行し、性質はすべて成立した（`separate-clones`の既知の反例を除く）。
  一時複製の`config_shared_merge.continue_rebase`を、共有設定に限らずすべての競合を載せ直すcommit側で解決するよう変異させると、`conflict`の10通り目で性質2（内容の衝突で止まる）が破れた。
- 2026年12月1日に、人向けの時刻の表示だけを変えた`git_sync_lock.py`・`background_sync.py`（2daeac0d8）で全シナリオを実行し、性質はすべて成立した（`separate-clones`の既知の反例は同じ98通り）。
- 2026年12月1日のef3a2f197は対象のうち`background_sync_test.py`の単体試験（予約の入口の判定）だけを変え、検査が実行するコードと網羅検査の枠組みは前回の全シナリオの実行時と同じだったため、全シナリオを再実行せずに記録を進めた。
- 2026年12月2日に、WIの一括指定を復元した実装で全6シナリオの1,639通りをLinuxで実行した。
  `separate-clones`の既知の98通りを除き、性質の違反はなかった。
  裏の同期の補助試験も18件成功した。
  網羅検査は共有の同期処理の性質を確かめる。
  一括指定の候補選定・確認・適用直前の照合は、一括操作のCLI試験で別に確かめる。
- 2026年12月2日の境界分離後、Linuxで全6シナリオの1,639通りと実Gitの補助試験19件を実行した。
  既知の98通り以外の違反はなかった。
  一括の補助試験では、変更のない確認済みの候補だけが処理されることを確認した。
- 2026年12月2日に受信を旧形式の移行から分け、Linuxで全6シナリオの1,639通りを再検査した。
  既知の98通り以外の違反はなかった。
  一括のadoptとrejectに`--skip-push`を渡す実Gitの対照では、旧予約があってもremoteの参照を変えずに対象の変更をローカルへ確定した。
- workerの場合は一時複製の`background_sync.py`のrebaseに`-Xtheirs`を加えた。
  `worker-conflict`の最初の順序で、worker側の送信によって競合を保つ性質が破れた。
  worktreeには変異を適用していない。
- 変更後も、守る性質の向きにコードを一時的に変えて失敗することを確かめてから戻す。
- 2026年12月3日に着手識別子を進捗点検の記録にも渡す実装で、Linuxの全6シナリオの1,639通りを検証した。
  既知の98通り以外の違反はなかった。
- 2026年12月5日に、pushの一時的な拒否の送り直しを`git_sync.push_with_retry`へまとめた実装で、Linux（Git 2.34.1）の全6シナリオの1,639通りを検証した。
  `separate-clones`の既知の98通りのほかに違反はなかった。
  履歴が進んだための拒否は従来どおり1回だけ送り直すため、既知の反例は変わらない。
- 同日、拒否の後は文言によらず上流の前進を先に確かめる形（`git_sync.upstream_advanced`）へ改め、Linux（Git 2.34.1）で全6シナリオを再検証し、6件成功・既知の反例1件の想定どおりの失敗だった（940秒）。
- 同日、上流が進んでいない`failed to update ref`（他の主体が参照をロック中）も一時的な拒否に加え、全6シナリオを再検証した（6件成功・既知の反例1件、795秒）。
- 同日、対象のうち`background_sync_test.py`の待ち方（時間の期限から作業スレッドの状態へ）だけを変えた。
  検査が実行するコードと網羅検査の枠組みは前回と同じため、補助試験の成功を確かめて全シナリオを再実行せずに記録を進めた。
- 2026年12月5日に、エージェントがリースを持つ`processing`の項目を変える状態遷移を、ローカル保存でなく同期した`Storage.mutation`と既存の`commit_guarded`（push競合の再試行前に上流のリースを照合）へ通した。
  この網羅検査の主体は`Storage.mutation`と`Mutation.commit`を直接呼び、`transitions.py`の分岐も`commit_guarded`も通らないため、検査が実行するコードは前回と同じで、全シナリオを再実行せずに記録を進めた。
  照合した側が上流の着手し直しで拒否されて変更を残さないことは、`wi/lease_test.py`の実Gitの2クローンの試験で確かめる。
- 2026年12月5日の`atk serve`の回線回復の変更（WI 20261204-093627-001）は、対象のうち`background_sync_test.py`へ、送信結果が届かないときに再送の前に同期先を読み直す単体試験を足しただけで、検査が実行するコードと網羅検査の枠組みは変えていない。
  補助試験25件の成功を確かめ、全シナリオを再実行せずに記録を進めた。
- 2026年12月5日に、pushの送り直しの変更（WI 20261204-132810-001）とdevelopの`background_sync_test.py`の追加を統合した版で、Linux（Git 2.34.1）の全6シナリオを再検証した（6件成功・既知の反例1件、988秒）。
  補助試験と関連試験279件も成功した。
- 2026年12月7日に、pushの拒否の後に上流が手元のHEADを含めば追加のpushをせずに成功とし、一時的な拒否の理由に`cannot lock ref`の値の不一致を加えた（WI 20261207-102602-001）。
  Linux（Git 2.47.3）の全6シナリオを1つのプロセスで再検証し、6件成功・既知の反例1件（98通り）の想定どおりの失敗だった（4,150秒、負荷平均約35の共有ホスト）。
  順序の数は403・17・395・199・38・587通りで、前回と同じだった。
  補助試験と関連試験274件も成功した。
  有界検査の範囲に、拒否の時点でremoteが手元のHEADを既に持つ状態を加えた（`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`）。
- 2026年12月7日に、WIの版の照合を撤去した（WI 20261207-184206-001）。
  対象のうち`wi/mutations/transitions.py`から採否の版の照合（`commit_guarded`へ渡す上流の確認から版の確認）を除き、リースの照合だけを渡すようにした。
  `git_sync_push_retry_bounded_test.py`は結果の名前と診断の文言だけを変えた。
  この網羅検査の主体は`Storage.mutation`と`Mutation.commit`を直接呼び、`transitions.py`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じで、全シナリオを再実行せずに記録を進めた。
  補助試験と関連試験（`git_sync_interleaving_test.py`、`git_sync_push_retry_bounded_test.py`、`background_sync_test.py`、`bulk_sync_test.py`、`lease_test.py`、`transitions_test.py`）の105件の成功（7件は網羅検査の変数がなくskip）を確かめた。
- 2026年12月7日に、`background_sync.schedule`の待つ指定（`wait_for_worker`）で、稼働中のworkerがあっても終了をロックで待ってから同期のworkerを実行する形へ改めた（WI 20261207-173625-001）。
  検査のWは`background_sync.run`を既定の引数で呼ぶため、検査が実行するコードは変わらないが、全6シナリオを再検証した（Linux、Git 2.47.3、405ab357c2）。
  6件成功・既知の反例1件（98通り）の想定どおりの失敗で、順序の数は403・17・395・199・38・587通りと前回と同じだった（2024秒）。
  待つ指定が稼働中のworkerの後に同期することは、`background_sync_test.py`の単体試験で確かめる。
- 2026年12月8日に、WIの操作の成功時に裏の同期の不健全を理由に終了コード3を返さず、警告と終了コード0にした（WI 20261208-004501-001）。
  対象のうち`wi/background_sync.py`の`finish_local_save`の戻り値と、その単体試験の期待値だけを変えた。
  網羅検査のWは`background_sync.run`を呼び、`finish_local_save`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じで、全シナリオを再実行せずに記録を進めた。
  補助試験と関連試験113件の成功（7件は網羅検査の変数がなくskip）を確かめた。
- 2026年12月8日に、pushの拒否行の照合を、Gitが状態の列を揃えて入れる複数の空白に対応させ、上流の前進の取り込みを1回に限る制限を外した（WI 20261208-051836-004）。
  Linux（Git 2.47.3、負荷平均約20の共有ホスト）で`separate-clones`（403通り、370秒）と`shared-clone`（17通り、12秒）を実行し、どちらも違反はなかった。
  `separate-clones`の既知の反例（98通り）は解消したため、`_KNOWN_FINDINGS`と`xfail`を外した。
  残る`conflict`（395通り、774秒）・`conflict-shared-clone`（199通り、407秒）・`worker-external`（38通り、18秒）・`worker-conflict`（587通り、588秒）も同じ日に同じ環境で実行し、すべて違反はなかった。
  有界検査は2回目の他の主体のpushと複数の空白の拒否行へ範囲を広げ、負の対照を`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`に記した。
- 2026年12月8日に、着手の所有を期限のない`owner`へ改め、エージェントの保留を拒否した（WI 20261208-102619-001）。
  対象のうち`wi/mutations/transitions.py`と`transition_preflight.py`の所有の照合と保留の判定だけを変え、`Storage.mutation`の呼び方、`push_pending`、commitの単位、`commit_guarded`に引数を渡す方法は変えていない。
  この網羅検査の主体は`transitions.py`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じである。
  Linuxで`shared-clone`（17通り）を実行して違反はなく、補助試験と関連試験137件の成功（7件は網羅検査の変数がなくskip）を確かめて、全シナリオを再実行せずに記録を進めた。
- 2026年12月10日に、`wi/mutations/transitions.py`の差し戻しの確定後に、レーンの登録へ返却を記録する処理を足した（WI 20261210-174447-001）。
  commitの単位、`push_pending`、Gitの操作と順序は変えていない。
  Linuxで全6シナリオの1,639通りを実行し、性質の違反はなかった。
  この網羅検査の主体は`transitions.py`を通らないため、確かめたのはGit同期の順序と性質が保たれることだけである。
  返却の記録（private-notesのロック中に待たずに取るレーンのロック）と回収の競合は対象外である。
  この競合そのものを並行させて確かめた検査はない。
  別に確かめたのは、返却を記録した後の再利用と回収の並行（`lane-allocation-interleavings`の`returned-reuse-vs-delete`）と、入口ごとに返却を終えてから回収する逐次の操作（`lane_cleanup_test.py`）である。
  同日、個別の差し戻しでも返却の記録をprivate-notesのロックの中へ移し、記録のときに履歴を読むようにした。
  commitの単位、`push_pending`、Gitの更新の操作と順序は変えていないため、Linuxで`shared-clone`（17通り）を実行して違反はなく、補助試験と遷移の試験655件の成功を確かめて記録を進めた。
  裏の同期と一括の補助試験も26件成功した。
- 2026年12月12日、期限付きの差し戻しの上限を確かめてから対象のメタデータを書き出すようにした。
  同期の排他とcommitの単位は変わらず、網羅検査の主体が呼ばない`transitions.py`の変更である。
  Linuxで`shared-clone`の17通りに違反はなかった。
  上限を超えた場合に先の項目も保存しないことは`waits_recheck_test.py`で別に確かめた。

---
verified-digest: 172eb0ddc7075a9db70c5b37e0247b8e5325a7d88fa6ba1ff0fe2d466a78e81c
name: git-sync-interleavings
user-invocable: false
description: >
  private-notesのGit同期のロック、pull、push、commit、分岐とrebase、WIの適用直前の照合、
  `_atk/wi/mutations/targets.py`の保存順序、`_atk/wi/legacy.py`の旧形式の移行、`_atk/wi/filenames.py`の新しいWIの連番の決め方を変える時と、
  それらへ触れた変更を検査せずに統合した後に、
  並行する複数の実行主体の全ての順序で更新が失われないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/git_sync.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_lock.py
  - agent-toolkit/agent_toolkit/_atk/git_sync_diagnostics.py
  - agent-toolkit/agent_toolkit/_atk/wi/sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/background_sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/background_sync_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/archive.py
  - agent-toolkit/agent_toolkit/_atk/wi/archive_writer.py
  - agent-toolkit/agent_toolkit/_atk/wi/archive_writer_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/restore.py
  - agent-toolkit/agent_toolkit/_atk/wi/restore_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/bulk_sync.py
  - agent-toolkit/agent_toolkit/_atk/wi/bulk_sync_test.py
  - agent-toolkit/agent_toolkit/_atk/wi/mutations/transitions.py
  - agent-toolkit/agent_toolkit/_atk/wi/mutations/targets.py
  - agent-toolkit/agent_toolkit/_atk/wi/legacy.py
  - agent-toolkit/agent_toolkit/_atk/wi/filenames.py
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
  `periodic-external`と`periodic-conflict`では、下表の`worker-external`と`worker-conflict`のWだけを定期同期に替える。
  通常cloneの定期同期では先端を照会し、変更があれば一時領域へ受信して再照会する。
  作業側への取り込みと追跡refの更新には共有ロックが要る。
  停止要求は列挙に含めず、`serve/periodic_sync_test.py`で共有ロック・照会・受信・再照会の待機と書き込みを分けて確かめる。
  明示同期も同じGit同期と排他の関数を使う。
- 対象の関数は次のとおりである。
  - `git_sync.py`の`repo_lock`、`pull`、`push_pending_commits`、`commit_and_push`、`_recover_matching_tree_divergence`、`_recover_redundant_divergence`、`ensure_not_rebasing`。
  - `git_sync.py`のrebaseを担う`_rebase_onto_upstream`と`continue_shared_settings_rebase`。
  - `wi/sync.py`の`Storage.mutation`、`pull`、`push_pending_commits`、`_redundant_terminal_divergence`。
  - `wi/filenames.py`の`next_seq`と`_first_seq`（新しいWIの連番）。
  - `wi/background_sync.py`の`run`、同期専用refまたは一時領域への受信、排他中の統合、確定したOIDの送信。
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
| 追加したWIは示した名前で残る（`same-second-add`。後続の同期の後、remoteの同じ名前に追加した本文がある） | 2つのホストが同じ秒に追加したWIが同名になり、rebaseの競合を解消するまで、そのホストは更新を保存できない |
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
circe（Linux）で、この時点までの6シナリオを完走し、それぞれ403・17・395・199・38・587通りの順序を調べた。
`separate-clones`の既知の反例だけが残り、他の性質は成立した。
通信失敗そのものはこの列挙の範囲外で、排他を解放して待ち、次の操作なしに回復する経路は`background_sync_test.py`で確かめる。

上限は3主体とする。
従来のシナリオでは各更新主体が1回ずつ更新する。
workerのシナリオでは2つの更新主体が各1回更新し、Wは受け取った更新を送受信する。
Wの起動1回の内側にある再試行は、製品コードの上限を使う。
既存の`git_sync_property_test.py`は1つのプロセスの操作列だけを扱い、並行する主体の順序はこの検査が初めて扱う。
その性質試験の負の対照（置換位置と期待する失敗）と所要の記録は、`docs/development/audit-records-languages.md`にある。
見出しは「agent-basics/skills/formal-verification/references/build-check.md：操作列と独立モデルの例：2026年12月6日」である。

2026年12月16日、基点11f9543fのLinuxの隔離環境で、追従対象の追加に合わせて背景・一括の同期26件、Git同期と共有の受付の全シナリオ9件、受付待ちとpush再試行の直接試験19件が成功した。
Gitリポジトリと送り先は試験の一時領域に限った。

2026年12月20日（circe、Linux）、レーンの割り当てと同時にWIを着手する変更（WI 20261220-011947-001）の作業ツリーで、上と同じ6シナリオと定期同期の2シナリオ、操作の終了時の性質、push再試行の有界検査、伝言の6シナリオを実行し、どれも違反は無かった。
`transition_entries`へ、担当が引き継ぐ前に割り当てをやめた差し戻しを表す引数（`unassigned`）を足した変更で、commitの件名と、レーンの登録に返却を残すかだけが変わり、同期の順序は変えていない。

2026年12月22日（euryale、Linux）、`git_sync.py`と`message_box.py`のdocstringが指す設計記録の名前だけを変えた（WI 20261221-185705-001）。
その後に、Git同期の全シナリオ9件（1,519秒）、伝言の6シナリオ、背景・一括の同期とpush再試行の試験30件を再実行し、違反はなかった。
終了待ちと合わせた後は、docstringを除く構文木の一致を確かめ、伝言の全6シナリオと変異5件の検出を再確認した。

2026年12月22日、2つのホストが同じ秒に新しいWIを追加するシナリオを加えた（前日にcirceとeuryaleのWIが同名になった不具合の修正）。

| シナリオ（テストのID） | 主体 | 各主体の操作の上限 |
| --- | --- | --- |
| `same-second-add` | A@xの新しいWI、W@x、B@yの同じ秒の新しいWI | AとBは追加各1回、Wは裏の同期を1回起動 |

`same-second-add`は、製品の`filenames.next_seq`で名前を決め、最初の連番を選ぶ乱数だけを、AとBで重ならない固定値へ差し替える。
乱数が重なった場合の競合は列挙しない。
同日、euryale（Linux、負荷平均が最大で約50）で全ての660通りを1063秒で実行し、違反は無かった。
続けて残りの同期の8シナリオ、伝言の6シナリオ、push再試行と裏の同期などの直接試験45件も実行し、どれも違反は無かった。

## 既知の反例

現在登録している既知の反例はない（`_KNOWN_FINDINGS`は空）。
2026年12月8日まで、`separate-clones`の性質1（操作の終了時）を98通りの既知の反例として`xfail(strict=True)`で記録していた。
別ホストのpushが自分の取り込みと再送の間に入ると、再送の後に上流が再び進み、取り込みを1回に限っていた`_retry_push`が失敗を返していた（受理前の失敗30通り、受理後の未push68通り）。
上流が進むたびに回数と期限の内側で取り込む形（WI 20261208-051836-004）へ改めた後、`separate-clones`の403通りで違反はなく、xfailを外した。

## tellの共有の受付

`agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py`は、`message_box.post`・`message_box.claim`の順序を本書の網羅検査と同じ枠組み（`scheduled_git`、`_Run`）で列挙する。
2つの関数は、`atk wi process-loop tell`の伝言をprivate-notesの共有の受付で届ける。
送り手Tと2つのスーパーバイザーS1・S2は別々の複製を使い、各主体は1回ずつ操作する（Tは伝言か取り消しを1件書いてpush、S1・S2は受付を1回取得して印をpush）。
後続の取得は他の主体が動かない状態でS1・S2の順に2回ずつ行う。
各スーパーバイザーは別の場所とし、製品の取り込み（`Inbox._claim_messages`）で項目にした伝言と、契約に残る指示（`kept`）を数える。
3回以上の取得、3つ以上のスーパーバイザー、印のpushの通信失敗、スーパーバイザーの状態保存の前の停止は列挙しない（停止は`supervisor_delivery_test.py`の単体試験で確かめる）。

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py
```

| 性質 | 破れたときの害 |
| --- | --- |
| 伝言を失わない（後続の取得の後にremoteにある） | `/intervene`の依頼がどのオーケストレーターにも届かない |
| 印の順序はすべての複製で同じ | ホストごとに配達者の判定が分かれ、二重配達か未配達になる |
| 1回限りの伝言は1つのスーパーバイザーからだけ届き、宛先があればその場所に限る | 同じ依頼が2つのオーケストレーターへ届くか、どこにも届かない |
| 1回限りの伝言の取り消しの知らせは、伝言を受け取ったスーパーバイザーへ1回だけ届く。届く前に取り下げた伝言には出さない | 依頼を進めている場所へ取り消しが伝わらない |
| 続けて守る指示は、取り消しと置き換えの後の有効な指示だけが、全部の場所の契約に残る。同じ伝言は同じ場所へ2回届かない | 指示が片方の場所にしか効かないか、取り消した指示に従い続ける |

2026年12月8日（Linux、Git 2.47.3、負荷平均約20の共有ホスト）に、`tell-two-supervisors`（伝言1件、9通り、10秒）と`release-two-supervisors`（先に置いた未配達の伝言の取り消し、98通り、196秒）を実行し、どちらも違反はなかった。
`first_marks`（現在の`read_marks`）の`git log`から`--reverse`を外し、最後に現れた印を有効とする変異では、`tell-two-supervisors`の9通りのうち2通りで同じ伝言が2回届いた（worktreeには適用せず、戻した後に元の結果へ戻ることを確かめた）。
この網羅検査は`post`と`claim`を列挙し、送り手の照会（`--status`）は列挙しない。
待つ照会（`tell --status <ID> --wait <秒数>`）では、`message_box.observe`が1回の照会で受付を取得して印を読む（未送信のcommitのpushと旧形式の移行をしない）。
CLIの`_tell_wait`がその照会を繰り返し、結果を5つ（配達の印あり・上限まで未配達・取り下げ・取り消し済み・確認不能）に分ける。
上限まで未配達は、最後に終えた照会で確認できる履歴に印が無かったという意味で、上限の時刻まで印が無いことは確かめない（上限で打ち切った照会と上限後に終えた照会は数えない）。
使用法の誤り（終了コード2）で返すのは、上限内に終えた照会で次の2つがそろった時だけで、5つの結果に含めない。
1つは手元の履歴を確かめられたこと（`message_box.observe`の`confirmed`。remoteがあれば手元がupstreamと一致し、remoteが無ければ手元が唯一の履歴）、もう1つはその照会が作業ツリーから読んだ受付に伝言が無いことである。
履歴の上の不在そのものは検査しない（未commitの削除などは区別しない）。
同じIDでも、同期の失敗、上限内に照会を終えられない時、remoteがあるのにupstreamが無いか未送信のcommitがある時、保存先を読めない時は確認不能とする。
これらと取得の性質は`uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/loop/message_box_wait_test.py`の直接試験で確かめる。
2026年12月11日（Linux）に、`message_box.status`から待つ照会を分けた変更で、上の2シナリオ（9通り・98通り）を実行し、違反は無かった。
同じ日に、送信を従来の取得へ戻し、待つ照会の入口を保存先の解決だけ（`wi_sync.existing_environment`）にした変更の後に、同期の網羅検査の7項目と伝言の2シナリオを再実行し、どれも違反は無かった。
同じ日に、この変更へdevelopの`0228c0f7d9`を取り込んだ後にも、同期の網羅検査の7項目と伝言の2シナリオを再実行し、どれも違反は無かった。
7項目は`test_every_interleaving_keeps_sync_contract`の6シナリオと`test_separate_clones_publish_every_update_by_operation_end`である。
網羅検査は配達側の回帰の確認であり、待つ照会の契約は上の直接試験で確かめる。
2026年12月19日（Linux）に、続けて守る指示を全部の場所へ届け、宛先を加える変更（WI 20261219-111647-001）で、性質を上の表へ分けて次の6シナリオを実行し、どれも違反は無かった。

| シナリオ | 順序 | 所要時間 |
| --- | ---: | ---: |
| `tell-two-supervisors` | 9 | 8秒 |
| `release-two-supervisors` | 98 | 106秒 |
| `addressed-two-supervisors`（S2だけを宛先にした伝言） | 7 | 5秒 |
| `keep-two-supervisors`（続けて守る指示） | 9 | 8秒 |
| `release-kept-two-supervisors`（先に置いた続けて守る指示の取り消し） | 108 | 124秒 |
| `replace-kept-two-supervisors`（同じく置き換え） | 108 | 124秒 |

同日、古い予約の形式の移行（`_atk/wi/legacy.py`の`migrate_legacy_reservations`）を同期から撤去した（WI 20261219-225633-001）。
Linuxで同期の網羅検査の全範囲（9件、1,093秒）と、上の6シナリオを実行し、順序の数は変わらず、違反は無かった。

同日、`--status`の表示に使う照会（`_read`）へ、全部の場所へ届く伝言かの区別と配達の結果（`Outcome`）を足した後と、取り消しの知らせの結果を対象の印から決めるように変えた後にも、それぞれ6シナリオを実行し、順序の数は同じで違反は無かった。

2026年12月22日（Linux）、取り消しと置き換えが遡る伝言の全部を1つの一覧で渡す変更（WI 20261222-101825-001）の後に、6シナリオを実行し、順序の数は同じで違反は無かった。
同期の順序は変えていないため、同期の網羅検査は動かしていない。

旧版の印と混在する順序、後から動かし始める場所は列挙せず、`message_box_test.py`の直接試験で確かめる。

2026年12月22日、終了待ちの場所（`message_box.View.draining`）が、宛先のない未受領の1回限りの伝言を受け取らない判定を加えた（WI 20261221-101023-001）。
Linuxで上のシナリオを再実行し、違反はなかった。
列挙する場所はどれも終了待ちでなく、終了待ちの場所の受け取りは`agent-toolkit/agent_toolkit/_atk/loop/supervisor_drain_test.py`で直接確かめる。
同日、上の2つの変更（遡る伝言の一覧と、終了待ちの判定）を合わせた後にも6シナリオを実行し、違反は無かった（順序は9・98・7・9・108・108通り）。

## pushの送り直しの有界検査

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、通常の経路と上流の照合付きの経路で、pushの拒否からの回復を列挙する。
対象は、remoteが直前のpushの処理中に返す一時的な拒否と、remoteが手元のHEADを既に持つときの拒否である。
通常のテストに含まれる。
`git_sync.push_with_retry`とその呼び出し元を変えるときは、範囲・性質・負の対照・実行コマンドを`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`で読んで再実行する。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

通常の範囲（変数なし）は全シナリオが`skip`のため、拡張の範囲で反例を早く出す`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=first`で1シナリオだけを実行する。
所要は各約7秒で、`follower-by-own-mark`だけは約83秒である（2026年12月19日、Linux）。

`rebase-prefers-local`・`unlocked-periodic-tracking`・`first-seq-always-one`は変数`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT`へ指定する。
`last-mark-wins`・`kept-to-one-place`・`follower-by-own-mark`は変数`AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT`へ名前を指定して当てる。

- `rebase-prefers-local`: `git_sync._rebase_onto_upstream`を、rebaseのコマンドへ`-Xtheirs`を加えるGitの実行関数を元の関数へ渡す版へ差し替える。
  期待する失敗は、`conflict`の10通り目で本書「性質と害」の性質2（内容の衝突で止まる）が破れることである。
- `unlocked-periodic-tracking`: 定期同期の受信時に排他の外で追跡refを読み直す。
  `periodic-external`で性質「共有cloneの操作はロックの内側」が破れる。
- `first-seq-always-one`: `filenames._first_seq`が常に1を返す、修正前の決め方にする。
  期待する失敗は、`same-second-add`で同名の追加が競合し、性質「追加したWIは示した名前で残る」が破れることである。
- `last-mark-wins`: `message_box.git_command`を、印の`git log`から`--reverse`を除く版へ差し替え、`message_box.read_marks`が印を逆の順に並べ、最後に現れた印を有効とするようにする。
  期待する失敗は、`tell-two-supervisors`の9通りのうち2通りで、本書「tellの共有の受付」の性質「1回限りの伝言は1つのスーパーバイザーからだけ届く」が破れる（同じ伝言が2回届く）ことである。
- `kept-to-one-place`: `message_box.View.broadcast`を常に偽にし、続けて守る指示も最初の印の1か所だけへ届ける。
  期待する失敗は、`keep-two-supervisors`で片方の場所の契約に指示が残らないことである。
- `follower-by-own-mark`: `message_box.View.settled`が、取り消しの対象を受け取った場所を見ずに、取り消し自身の最初の印で届ける場所を決める。
  期待する失敗は、`release-two-supervisors`で、伝言を受け取った場所と取り消しの知らせが届く場所が食い違うことである。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

過去に`git_sync.py`の一時的な複製へ次の変異を適用し、`AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS=first`で確かめた。
複製は`PYTHONPATH`で開発環境の`agent_toolkit`より先に読ませ、worktreeの`git_sync.py`はそのまま保つ。

- `_recover_redundant_divergence`の冗長性の確認を削る: `shared-clone`の2通り目で、成功を返したBの更新が失われた。
- `_push_pending_commits_impl`の`fetch`を祖先関係の判定の後へ移す: `shared-clone`の2通り目で性質1（操作の終了時）が破れた。
- `_pull_impl`と`_push_pending_commits_impl`の`ensure_not_rebasing`を削る: `conflict-shared-clone`の35通り目で性質2が破れた。
- `_pull_impl`と`_push_pending_commits_impl`の`rebase @{u}`を`rebase -Xtheirs @{u}`にする: `conflict`の10通り目と`conflict-shared-clone`の35通り目で性質2（内容の衝突で止まる）が破れた。
  この性質を加える前の検査は、この変異でも`conflict`の403通りすべてで違反なしと判定した。
  この変異は複製の代わりに、読み込んだ`git_sync`の2つの関数だけを変異後の定義へ差し替えるpytestのプラグインで適用した。
- 変異を戻した複製は、worktreeと同じ内容であることを`diff`で確かめ、`shared-clone`で元の結果（17通り、違反なし）へ戻った。
- 一時複製の`config_shared_merge.continue_rebase`を、共有設定に限らずすべての競合を載せ直すcommit側で解決するよう変異させると、`conflict`の10通り目で性質2（内容の衝突で止まる）が破れた。
- 一時複製の`background_sync.py`のrebaseに`-Xtheirs`を加えた。
  `worker-conflict`の最初の順序で、worker側の送信によって競合を保つ性質が破れた。
  worktreeには変異を適用していない。

## 欠陥と検証の誤りの区別

反例の各行は、主体と、その主体が実行したGitのコマンドである。
各行を実際のコードの分岐で起こりうるかを確かめ、起こらない行があれば検査の枠組み（`_git_op`の分類、`_atk_update`の流れ、前提）の誤りとして直す。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
欠陥の見逃しを防ぐため、`_judge`と`_follow_up`の性質変更は意図した契約変更の根拠（テストまたはcommit説明）がある場合に限定し、根拠がなければ実装または検査枠組みを直す。

## 追従

検証対象の操作で共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`verifies`へ加える。

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  本リポジトリでは、pyfltrの`ci`と`fast`のサブコマンド（`--review-static`、統合時の検証、CI、`make format`）が全スキルの記録を検査する。
  commit時は`verification-records`のhookが変更に当たるスキルの記録だけを検査し、`pyfltr run --commands=fast`は照合しない。
  未検証差分の通過を防ぐため、検証成功を確かめた後に限って`uv run --frozen pyfltr verification-sync --update .claude/skills/git-sync-interleavings/SKILL.md`で記録を進める。
- 完了WIの退避は`wi/archive_writer.py`で共有済みの先端から別のindexで月単位のcommitを作り、通常のpushで先着を優先する。
  再開は`wi/restore.py`で現物と台帳を同じ状態遷移に含める。
  退避の前後の競合と再開は一般の同期順序の列挙とは別に、実Gitで`wi/archive_writer_test.py`と`wi/restore_test.py`を実行して確かめる。
- 一括操作の取得・適用直前の受信、排他と候補の同一性照合は`wi/bulk_sync.py`、承認済みの状態遷移の確定は`wi/mutations/transitions.py`が担う。
  境界と実Gitの補助試験は`verifies`の対象に含める。
  既に受け取った候補を限定する処理や表示だけを変えたときは、一括CLIの試験で確かめる。
  `wi/bulk.py`で受信・確認・適用の順序を変える時や、`wi/mutations/transition_cli.py`で送信設定を渡す方法を変えるときは、同期境界の変更として検証する。
  一括の候補取得と適用直前の受信は`pull_remote`を使い、旧形式の移行も送信もしない。
- Gitの起動、ロックの区間、remoteへの操作の追加と順序の変更は、`_launch`と`_RepoLock`を差し替える枠組みが自動で対象に含める。
  WIの状態遷移の流れ（`push_pending`の有無、commitの単位）を変えたときは`_atk_update`を合わせる。
- 2026年12月1日〜14日の追従実行履歴は`docs/development/audit-records-interleavings.md`「.claude/skills/git-sync-interleavings/SKILL.md：追従：2026年12月1日〜14日」にある。
- 2026年12月22日、ユーザーが未確認の返事を持つUWIを退避から外し、ユーザー自身の採否でその印を外す変更をした（WI 20261222-121525-001）。
  変えたのは`wi/archive_writer.py`の候補の条件と`wi/mutations/transitions.py`が書く項目で、Gitの操作とロックの順序は変えていない。
  Linuxで網羅検査の10件（757秒、4プロセス）と補助試験43件が成功し、変異`rebase-prefers-local`を検出した（ほかの変異は実行していない）。
  同日、`develop`の終了待ちの変更（WI 20261221-101023-001）と合わせた後に、Linuxで網羅検査の10件（1,530秒、1プロセス）を再実行し、違反はなかった。
  同日、公開済みの`develop`（bcfe09e2dd）を取り込んだ後は、増えた変更が`message_box.py`だけで同期の順序を変えないため、伝言の6シナリオだけを再実行し、違反はなかった。
  同日、返事なしで閉じたUWIにも印を付ける変更（`wi/mutations/transitions.py`）の後に、網羅検査と補助試験の38件（1,571秒、4プロセス）を再実行し、違反はなかった。
  同日、`develop`（e862429de4）と合わせた後に、Linuxで網羅検査の10件（1,776秒）、伝言の6シナリオ、補助試験を再実行し、違反はなかった。
  同日、未確認の返事を持つUWIを退避しないことの試験を`archive_writer_test.py`へ足した。
  同期の処理は変えていないため、退避・裏の同期・一括操作・復元の補助試験だけを再実行し、成功した。

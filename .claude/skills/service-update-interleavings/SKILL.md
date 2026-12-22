---
verified-digest: b3eefd824fc0f0a26aa87f6120ce385eeae39cc888255950daa29505ae3f752c
name: service-update-interleavings
user-invocable: false
description: >
  agents_serverの世代交代で旧世代が行う更新の準備（`agent-toolkit/agent_toolkit/_agents_server/service_coordinator.py`の
  `prepare`・`_freeze_turns`・`_supervise`・`abort_update`・`commit_update`・`cancel_preparations`と、
  `service_turns.py`の`TurnGate`）の静止、期限、取消、公開、確定の扱いを変える時と、それらへ触れた変更を検査せずに統合した後に、
  全ての順序で書き込み所有者の二重化、受理済みのturnの消失、静止の解除漏れが起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_agents_server/service_coordinator.py
  - agent-toolkit/agent_toolkit/_agents_server/service_acceptance.py
  - agent-toolkit/agent_toolkit/_agents_server/service_adoption.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_move.py
  - agent-toolkit/agent_toolkit/_agents_server/service_turns.py
  - agent-toolkit/agent_toolkit/_agents_server/service_update_interleaving_test.py
---

# 旧世代の更新準備の受理・静止・取消・公開・確定の網羅検査

このスキルが扱う網羅検査は、agents_serverの世代交代のどの順序でも、書き込み所有者の二重化や受理済みのturnの消失が起きないことを確かめるためにある。

`agent-toolkit/agent_toolkit/_agents_server/service_update_interleaving_test.py`は、旧世代の更新準備の有界の網羅検査である。
実際の`ServiceCoordinator`と`TurnGate`のコードを1つのイベントループで動かし、主体ごとの手順の順序を保ったすべての合流を列挙して性質を確かめる。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS=all uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_agents_server/service_update_interleaving_test.py
```

- 変数がないときは、840通りと120通りの2シナリオと、配送確定・期限・公開を含む420通りのシナリオを`skip`にする。
  残る6シナリオ（合計144通り）を通常の試験（`make test`、CI）で実行する。
  全9シナリオは1,524通りである。
- 同世代の公開境界は別の有限範囲で検査する。
  先発の終了と退役の順序を保ち、同世代の後発の公開と別世代の公開を合流させる12通りを列挙する。
  実際の索引に対して、生存する先発は上書きされず、先発の退役は後発の所有記録を消さず、新しい受付から旧版に戻らないことを確かめる。
  プロセスの生死は代用する。
  生存確認を無効にした対照では、生存中の上書きを拒否できず失敗した。
- Linuxで更新の起動確認が先に通常受付を持つ条件は`service_acceptance_namespace_test.py`で検査する。
  受付なし、PID非可視、ネットワークだけが非到達、確認中に別の受付へ切り替わる各場合について、通常候補の予約前と公開前にそれぞれ拒否することを確かめる。
  通常領域への接続を確認できない時に隔離側だけで起動を確かめる経路は、`pytools/_internal/warmup_agents_server_protocol_test.py`が検査する。
- 環境変数で実行される重いシナリオは、試験ファイルの指定（`agent-toolkit/agent_toolkit/_testing/exhaustive_marks.py`）で試験全体の打ち切りを外し、CPU上限を列挙の量に見合う値へ上げる。
  ホストの負荷で所要が延びても、上のコマンドとプロジェクトの既定の起動（`uv run --frozen pytest -n0 <試験ファイル>`に環境変数を付ける形）のどちらでも打ち切りで落ちない。
  ハングは1つの順序の実行の上限（`_ORDER_TIMEOUT_SECONDS`、60秒）で検出する。
- 出力はシナリオごとに、順序の数、所要、公開の有無と後続の起動の結果（`published/later`）の分布、違反した性質と最初の反例（手順の列）である。

## 対応と前提

主体と手順は次のとおり。
各手順の後に、待ちのない処理をすべてイベントループで実行する（`_settle`）。

| 主体 | 手順 | 実際のコード |
| --- | --- | --- |
| 受理済みのturn | 開始前に`admit(new_turn=True)`で受理済み。`turn.deliver`で登録と配送が確定し、`turn.finish`で実行を終える（どちらか一方のみ、または起きないシナリオもある） | `TurnGate.admit`のticketと、配送済みの結果待ちに使う`observe_until_preparing` |
| 公開元 | `publisher.prepare`（準備の要求）、`publisher.stages`（静止の後の射影の静止が終わる）、`publisher.decide`（公開の判断） | `ServiceCoordinator.prepare`、`ProjectionHub.freeze`の待ち、`ServiceCoordinator.publish`の公開と確定・取消 |
| 期限 | `deadline.expire` | `_freeze_turns`の`update.expired` |
| 終了要求 | `shutdown.cancel` | `service.run`の周回の`cancel_preparations` |
| 後続の起動 | `later.admit` | 別の接続の`admit(new_turn=True)` |

- `publisher.decide`は、準備が成功を返していれば受付先を新世代へ書き換えて`commit_update`を送り、そうでなければ公開せずに`abort_update`を送る。
  修正前のコードには`abort_update`がなく、検査は修正前の公開元と同じく旧受付先の確定を送る。
  準備が未完了のまま判断する順序は、公開元の`prepare_update`の応答待ちが期限に達した場合に当たる。
- 期限と終了要求は一度起きると続く。
  期限は準備の開始から数えるため、準備の前に起きた期限は準備の開始後に到来したものとして扱う。
  終了要求は`service.run`の受付の周回ごとに`cancel_preparations`を呼ぶため、後から始まった準備も取り消す。
- 前提:
  - 1手順は、外部から与える1つの出来事（RPCの到着、待ちの解除、期限の到来）と、その後に待ちのない処理をすべて実行することである。
    同じ時点に2つの出来事が届く順序は、どちらかを先にした順序として列挙される。
  - 公開元のプロセスは生存し続ける（`process_alive`は常に真）。
    公開元の終了による解除は`service_coordinator_test.py`と`service_publication_test.py`の既存の試験が扱う。
  - 世代索引は辞書で代用し、`restore_generation`は何もしない。
    射影と登録は代用し、射影の静止だけを`publisher.stages`まで待たせる。
  - 範囲は、更新1件、受理済みのturn1件、後続の起動1件、期限1回、終了要求1回である。
    同じ取消を公開元が確定の後に送る順序は、公開元の手順が生成しないため範囲の外とする。
  - 後続の起動が2件以上同時に届く順序は範囲の外とする。

## 性質と害

性質は、`ServiceCoordinator`の準備・静止・監視・取消のdocstringと、`docs/development/design-agents-server.md`「更新準備・静止・確定」から導いた。
WI 20261129-171031-001の完成条件も根拠にした。
文面は、実装を担当していない別の担当が契約と照らしてレビューし、指摘に沿って性質1の公開時点の判定と性質3の前提を加えた。

| 性質 | 破れたときの害 |
| --- | --- |
| 性質1（単一の書き込み所有者）: 公開元が受付先を新世代へ公開する時点で、旧世代に受付処理中の新しいturnはない。公開の後、旧世代は新しいturnを受け付けない。公開を見送った場合、旧世代は後続の起動を受け付け続ける | 新旧の世代が同じ会話の状態へ並行して書き込む。または公開しないまま旧世代も受付を止める |
| 性質2（受理済みの作業の保全）: 準備の取消は受理済みのturnを取り消さず、公開を見送った準備では会話の移動も受付先の変更も起きない | 受領した入力や実行中のturnの結果が失われる |
| 性質3（停止しない）: すべての手順の後、準備の要求は応答（成功か失敗）を返し、準備は解除され、後続の起動は受け付けられるか移動を求められる | 2026-11-29の旧世代2.320.0のように、起動・照会・終了が止まる |
| 性質4（配送後と実行終了を分ける）: 配送の確定後、期限・終了要求なく静止と射影の準備を終えられる順序では、実行終了を待たずに公開する。配送が未確定なら待つ | 作業が終わるまで管理サービスの公開が進まないか、未配送の入力を失う |
| 性質5（同世代の公開境界）: 同じ世代の後発は生存する先発を上書きして公開できず、先発の退役は後発の所有記録を消さず、新しい世代の公開後の受付は旧版へ戻らない | 性質1と同じ（同じ会話の状態へ2つのプロセスが並行して書き込む）か、受付先の記録を失う |

検査の`_final_violations`が性質1〜4を判定し、性質5は`test_same_generation_cannot_publish_over_a_live_owner_or_retire_its_replacement`が判定する。
性質1の公開時点の受付処理は`_decide`が公開の直前に、公開後の受付は`_later`が受け付けた時点で判定する。
性質3は、公開元の判断・期限・終了要求のうち少なくとも1つが起きることを前提とする。
各シナリオはそのどれかを必ず含み、どれも起きない実行（公開元が生存したまま判断せず、期限も来ない）は範囲の外とする。
実際の期限は準備ごとの時計で必ず到来する。

## シナリオと結果

2026年12月22日、移していない終了済みの会話の資源を閉じられない時に、元の世代の登録の有無を確かめるよう変えた後に、Linuxで21件を実行して違反はなかった（WI 20261222-142745-705）。
性質とモデルは変えていない。
同日、`develop`（e862429de4）と合わせた後にも21件を再実行し、違反はなかった。

2026年12月21日、閉じ終えた生I/Oを持つ会話の移譲と再試行の一時停止を変え、`service_coordinator.py`から受付の公開・取り込み・移譲の予定を別ファイルへ分けた後に、Linuxで21件を実行して違反はなかった（WI 20261218-161811-002）。
性質とモデルは変えていない。

2026年12月19日、旧世代の退役と会話の解放を変更した後にLinuxで21件を実行した。
更新順序と同世代の公開境界が合格し、`freeze-without-waiting`と`observe-ignores-preparing`の変異を検出した。

2026年12月1日の検証（コミット `ef9ac7688`）の7シナリオでは、全1,044通りに違反はない。

| シナリオ | 順序の数 | 結果の分布（`published/later`） |
| --- | --- | --- |
| `turn-finishes-publish` | 20 | 公開して受付4、公開して移動11、見送って受付5 |
| `turn-held-deadline` | 20 | すべて見送って受付 |
| `turn-held-shutdown` | 20 | すべて見送って受付 |
| `turn-finishes-deadline-shutdown` | 840 | 公開して受付42、公開して移動140、見送って受付658 |
| `turn-held-deadline-shutdown` | 120 | すべて見送って受付 |
| `turn-held-silent-publisher-deadline` | 12 | すべて見送って受付（公開元は判断しない） |
| `turn-held-silent-publisher-shutdown` | 12 | すべて見送って受付（公開元は判断しない） |

公開して受付の結果は、後続の起動が公開より前に受け付けられて終わった順序である。

2026年12月2日の実装を検証したLinux環境では、全9シナリオの1,524通りに違反はなかった。
2026年12月8日、取り込みが期限切れで失敗した旧資源を元の世代で閉じる`service_coordinator.py`の変更（WI 20261208-051836-003）の後に、Linuxで全9シナリオ（1,524通り）を再実行し、違反はなかった。
同日の後の検証は、受付先でない世代が未参照の資源を回収する変更（WI 20261208-090655-001、WI 20261208-090618-001）を加えた実装に対応する。
この実装ではLinuxで全シナリオ（`AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS=all`）の試験21件が合格した。
2026年12月9日、同じ世代に上書きされた受付を常駐の点検で取り戻す`service_coordinator.py`の変更（WI 20261209-105547-001）の後に、Linuxで同じ全シナリオの試験21件を再実行して合格し、`verified-digest`をこの実装へ進めた。
追加した配送確定と実行終了を分けた2シナリオの結果を次に示す。

| シナリオ | 順序の数 | 公開時に旧世代の実行が継続中 | 実行終了後に公開 | 公開見送り |
| --- | --- | --- | --- | --- |
| `delivered-turn-publish` | 60 | 18 | 36 | 6 |
| `delivered-turn-deadline` | 420 | 91 | 203 | 126 |

この2シナリオで待つ実行はイベントで代用する。
実際の管理サービス間で会話が移る境界は `service_publication_deferral_test.py` のプロセス試験で確かめる。

- 修正前のコード（`407ddeec2`の`service_coordinator.py`）では、受理済みのturnが終わらない5シナリオで性質3が破れた。
  例（`turn-held-deadline`）: `deadline.expire`、`publisher.prepare`、`later.admit`、`publisher.stages`、`publisher.decide`の後も、準備の応答が返らず、後続の起動が待ち続ける。
- この検査の作成時に、修正後のコードで性質1の反例が見つかった。
  例（`turn-finishes-deadline-shutdown`）: `deadline.expire`、`publisher.prepare`、`turn.finish`、`shutdown.cancel`、`publisher.stages`、`publisher.decide`、`later.admit`。
  静止を終えて射影の静止を待つ準備が終了要求で取り消されても成功を返し、公開元が公開した一方で、監視は取消を見て旧受付のまま静止を解いた。
  `fix(agents-server): 静止後の段で取り消した準備を成功として返さないようにする`で、取り消された準備を最後の段の後で失敗として返す形に直した。
- 同じ作成時に、監視の`asyncio.wait`が確定と取消の両方の完了を待っていた（`return_when`の既定）ため、確定の後も公開元の生存確認の周期まで静止を解かないことが見つかり、同じcommitで直した。

2026年12月22日、`service_adoption.py`・`service_session_move.py`の終了の判定を、登録簿とturnの区分へまとめた（WI 20261222-114526-002）。
受け入れる状態と操作の順序は変えていない。
Linuxで全シナリオ（21件）に違反はなく、変異`freeze-without-waiting`・`observe-ignores-preparing`を検出した。
`service_adoption.py`の判定はモデルの外で、`turn_phase_test.py`が直接確かめる。
`service_session_move.py`の終了の判定は`service_session_move_test.py`が確かめる。
同じファイルの解放の区分（`RELEASED_PHASES`）だけは、置き換え前後の条件の読み比べで確かめた。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `freeze-without-waiting`: `service_turns.TurnGate.freeze`を、受付処理中の新しいturnの終了を待たない版へ差し替える。
  期待する失敗は、本書「性質と害」の性質1（公開時点の受付処理）が通常の範囲の公開元が判断するシナリオで、性質3が`turn-held-silent-publisher-deadline`で破れることである。
- `observe-ignores-preparing`: `service_turns.TurnGate.observe_until_preparing`を、準備の開始で配送確定後の結果待ちを解かず観測の終わりだけを待つ版へ差し替える。
  期待する失敗は、通常の範囲の`delivered-turn-publish`で本書「性質と害」の性質4が破れることである。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

過去に一時的に適用した変異の記録は次のとおりである。

- 当初の7シナリオ版では、作業ツリーのコードへ次の変異を一時的に適用し、`AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS=all`で確かめてから戻した。
  - `prepare`の最後の取消の確認を外す: `turn-finishes-deadline-shutdown`で性質1が破れた。
  - `cancel_preparations`が静止を終えた準備も取り消す: `turn-finishes-deadline-shutdown`で性質1が破れた。
  - `_supervise`の取消の確認を外す: 全7シナリオで性質3が破れた。
  - `_freeze_turns`が期限を待たない: `turn-held-silent-publisher-deadline`で性質3が破れた。
  - 取り消した準備の監視が公開元を受付先として観測する: 全7シナリオで性質1（見送り後の受付）が破れた。
  - `TurnGate.freeze`が受付処理中の新しいturnの終了を待たない（`service_turns.py`）: 公開元が判断する5シナリオで性質1（公開時点の受付処理）が、判断しない2シナリオで性質3が破れた。
  - `abort_update`が確定済みの準備も取り消す変異は、範囲の外の順序でしか違いが出ないため違反にならない（範囲の外の変異）。
  - 修正前のコード: 受理済みのturnが終わらない5シナリオで性質3が破れた。
  - 変異を戻した後、全7シナリオで違反なしの結果へ戻ったことを確かめた。
- 2026年12月1日、レーンの自動引き継ぎの走査（commit 9f07ad4cd）への追従で、変更なしの再実行が全7シナリオで違反なしだった。
  `TurnGate.freeze`が受付処理中の新しいturnの終了を待たない変異で、公開元が判断する5シナリオが性質1、判断しない2シナリオが性質3で破れることを確かめて戻した。
  戻した後は全7シナリオが違反なしへ戻った。
- 現行の9シナリオ版では、配送確定後の結果待ちを準備開始時に解かない変異で、`delivered-turn-publish`と`delivered-turn-deadline`の2件だけが性質4で失敗した。
  変異を戻した後、全9シナリオが違反なしへ戻った。
- 性質2の受理済みのturnを取り消す変異は、準備の取消がticketへ触れる経路を持たないため作っていない。

## 欠陥と検証の誤りの区別

反例は、主体の手順の名前の列である。
各手順を実際のコードで起こりうるかを確かめ、起こらない手順があれば検査の枠組み（`_build`の代用、`_decide`の公開元の判断、`_persist`、前提）の誤りとして直す。
例えば、公開元が成功した準備に取消を送る順序は実際の`publish`では起こらない。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
欠陥の見逃しを防ぐため、性質を変えるのは意図した契約変更の根拠（docstring・設計資料・試験・commit説明）がある場合に限定し、根拠がなければ実装または検査枠組みを直す。

## 追従

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  本リポジトリでは、pyfltrの`ci`と`fast`のサブコマンド（`--review-static`、統合時の検証、CI、`make format`）が全スキルの記録を検査する。
  commit時は`verification-records`のhookが変更に当たるスキルの記録だけを検査し、`pyfltr run --commands=fast`は照合しない。
  未検証差分の通過を防ぐため、検証成功を確かめた後に限って`uv run --frozen pyfltr verification-sync --update .claude/skills/service-update-interleavings/SKILL.md`で記録を進める。
- 準備・監視へ新しい待ちや取消の経路を足したときは、外から与える出来事として手順へ加える。
  手順にしない待ちは、その中の順序が列挙されない。

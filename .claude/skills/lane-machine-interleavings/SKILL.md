---
verified-digest: 012891f626edc0d4eaeedf889d4da2bf64e8fd85e651d362a86d526223d2d144
name: lane-machine-interleavings
user-invocable: false
description: >
  常駐スケジューラーのレーンの状態機械（`agent-toolkit/agent_toolkit/_atk/loop/`の`lane_rules.py`・`work.py`・`machine.py`のレーンの遷移）と、
  レーンの作用の実行（`lanes.py`・`launches.py`）と担当の終了の取り込み（`sessions.py`）の起動・配送・停止・上申・再開・統合の枠の扱いを変える時と、
  それらへ触れた変更を検査せずに統合した後に、外部の結果と障害の全ての順序で、指示の二重配送・統合許可の重複・担当の停止前のWIの返却・停滞が起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/loop/lane_rules.py
  - agent-toolkit/agent_toolkit/_atk/loop/work.py
  - agent-toolkit/agent_toolkit/_atk/loop/machine.py
  - agent-toolkit/agent_toolkit/_atk/loop/lanes.py
  - agent-toolkit/agent_toolkit/_atk/loop/launches.py
  - agent-toolkit/agent_toolkit/_atk/loop/sessions.py
  - agent-toolkit/agent_toolkit/_atk/loop/jobs.py
  - agent-toolkit/agent_toolkit/_atk/loop/runner.py
  - agent-toolkit/agent_toolkit/_atk/loop/lane_interleaving_test.py
  - agent-toolkit/agent_toolkit/_testing/lane_interleaving_world.py
  - agent-toolkit/agent_toolkit/_testing/lane_interleaving_explore.py
---

# レーンの状態機械と作用の網羅検査

このスキルが扱う検査は、担当の起動・配送・停止の結果が不明なまま統括が止まり、上申と再開が重なっても、レーンが同じ担当へ指示を重ねず、WIを担当の停止前に返さず、止まったままにならないことを確かめるためにある。
レビューの往復ごとに障害の順序の組み合わせで新しい穴が見つかったため、1件ずつ直す代わりに全順序を探索する。

`agent-toolkit/agent_toolkit/_atk/loop/lane_interleaving_test.py`は有界の網羅検査（幅優先の明示状態探索）である。
偽のagents_serverとWIキュー（`Server`、`World`）は`agent-toolkit/agent_toolkit/_testing/lane_interleaving_world.py`にある。
出来事の列挙と性質（`_successors`、`_violation`、`_progress`）は同じ場所の`lane_interleaving_explore.py`にある。
状態の遷移は実物の`machine.step`と`lane_rules.lane_op`、作用は実物の`lanes.execute`（`launches`を含む）、runnerの取り込みは実物の`sessions.ended`・`sessions.gone`で動かす。
runnerはレーンの操作を`jobs.Jobs`の仕事として受け付け、仕事が残るレーンには次の操作を出さない。
探索は、返らない呼び出しの仕事と、返ったが周期がまだ畳み込んでいない仕事を実物の`jobs.Jobs`へ積み直し、受け付けない鍵のレーンを除いて操作を列挙する。
偽るのはagents_serverとWIキューの応答だけで、要求IDと配送IDの記録は実物と同じく冪等にする。
作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_LANE_MACHINE_INTERLEAVINGS=all uv run --frozen pytest -n 0 -s -o addopts='' -p no:cacheprovider --timeout 1500 agent-toolkit/agent_toolkit/_atk/loop/lane_interleaving_test.py
```

- 変数が無い時は小さい予算（`BUDGETS["ci"]`）で5シナリオと全ての陰性対照を通常の試験（`make test`、CI）で実行する（合計約16秒）。
- 全量（`BUDGETS["all"]`）は約3分かかり、到達した遷移が`REACHED`を含むことも確かめる。
- 出力はシナリオごとの到達状態数、回収の結果、到達した遷移の一覧、陰性対照ごとの最短の反例（手順の列）である。

## 対応と前提

| 外部の出来事（非決定の選択肢） | 実際のコード |
| --- | --- |
| 所有登録の作成: 作成、作成の後に統括の停止、返らない（`held`、後で返る）、登録を保存した後の準備の失敗（`prepare_failed`、登録は準備未完了のまま残る） | `lanes._create`、`atk lane create`、所有登録（`lane_records.session_directory`）の照合 |
| 統合済みレーンの回収: 回収、回収の判定で資源を保持（`retained`、終了1） | `lanes._delete`、`atk lane delete --lane` |
| 新規起動: started、pending、unknown（担当あり・なし）、refused | `launches.ensure`、`atk agents start-submit`・`start-status` |
| 引き継ぎ: started、pending、unknown（後任の候補あり・なし）、failed | `launches.handoff`、要求ID`handoff-<前任>`の`start-submit`と記録。同期の`start`は統括を待たせるので`blocking`とする |
| 起動中の記録の確定と、起動待ちの期限（`LAUNCH_WAIT_SECONDS`）の経過 | `lane_rules._pending` |
| 配送: 受理、受理済みで結果不明、未受理で結果不明、未配送 | `lanes._send`、`send_message`の`delivery_id` |
| 停止: `kill`で終了、`kill`の後も稼働中、中断の受理の後も返らない（`held`、担当の終了を待ち続ける） | `lanes._stop`（稼働中なら失敗として次の周期で止め直す）。`held`はレーンの仕事として残り、その間も他のレーンの操作、担当の報告、ユーザーの要求を列挙する。後で返る時（`returns`）は、受け付けた時のレーンで同じ操作を実行し直して結果を仕事に残し、畳み込み（`harvest`）は別の出来事にする |
| 統括の停止（各作用の外部の効果の後、結果の記録の前） | 同じ`lane_op`の再実行 |
| 担当の報告（plan_ready、integration_ready、integrated、blocked）。integratedを報告した担当はWIを採用済みにし、WIはキューを離れる | `LaneReported`、`observe.settled_states`（`World.settled`） |
| 担当の報告の無いturnの終了（待機記録にcompletedの行）と会話の消失（行は残らない） | `sessions.ended`の読み位置、`sessions.gone`、`held_ends` |
| runnerが待機記録を読み位置から読む周期と、会話の状態を照会する周期 | `runner._lanes` |
| 判断（accept・abandon、retry・ask_user・abandon_lane）とユーザーの再開・打ち切り・一時停止 | `JudgmentFinished`、`RequestReceived` |

- シナリオは所有登録を作る前のレーン（`create`）、起動前のレーン（`launch`）、実装中で担当が終わりうるレーン（`handoff`）、同じリポジトリで統合を承認済みの2レーン（`permits`）、一時停止して停止に再試行の上限まで失敗したレーン（`paused`）である。
- 予算は障害（作成が返らない、作成の準備の失敗、起動・配送の不明、担当のturnの終了と会話の消失、統括の停止、停止後も稼働中の担当、返らないkill、blockedや統合先が含まない報告）の回数とユーザーの要求の回数で、全量は2回と1回（`create`と`permits`は1回と1回）である。
- 状態の同一視は、配送IDと会話IDの名前を出現順に付け替え、時刻と世代番号を除いた写しで行う。
- 範囲の外: 相の期限超過の判断、選定、ユーザーの伝言、リース、killと作成以外の操作が返らない順序（各操作は1手順で返る）、記録と読み位置の書き込みの間の停止。
  同じ番号の次のレーンの選定は列挙せず、`keep-record`の性質（回収で番号を予約したか）で確かめる。
  起動中のレーンを間隔（`runner.PENDING_RETRY_SECONDS`）を置いて照会し直すことは`runner.py`が担う。
  周期のスレッドが外部を待たないことは`cycle_calls_test.py`が全呼び出し点で確かめ、引き継ぎの応答の保留中と、killが返らない間に、
  別レーンへ配送し後着の打ち切りを取り込むことは`lane_effects_test.py`が実物のrunnerで確かめる。

## 性質と害

| 性質 | 破れた時の害 |
| --- | --- |
| `one-job`: レーンの仕事が返ってから周期が畳み込むまで、そのレーンの次の操作を受け付けない | 同じ操作が結果の反映前に二度実行される（作用の通知も同じ実行器で二度送られる） |
| `keep-record`: 閉じたレーンの番号は、所有登録が残る間予約される（統合済みで回収だけを保持したレーンも含む） | 次のレーンが同じ番号を取り、前のレーンの所有登録と作業ツリーを自分のものとして引き取る |
| `start-prepared`: 担当は所有登録の準備が終わったレーンでだけ起動する | 準備に失敗した作業ツリーで担当が作業を始める |
| `one-id`: 同じ担当への同じ論理の指示（実装開始、同じHEADの統合許可）は1つの配送IDだけ | 統合許可が重なり、担当が同じ統合を2回行う |
| `one-permit`: 同じリポジトリで統合許可を受けたか受けた可能性がある担当のレーンは1つ | 2つの担当が同じ統合先へ並行して書く |
| `stopped-before-return`: WIを受付へ返す時、そのレーンの担当は全て止まっている | 返したWIを別のレーンが取り、止まっていない担当と重なる |
| `one-worker`: レーンで動く担当は1人 | 同じ作業ツリーへ2人が書く |
| `pause`: ユーザーが一時停止したレーンは、ユーザーの再開か打ち切りまで一時停止の上申にとどまる | ユーザーの一時停止が黙って解ける |
| `pause-reply`: 一時停止の成功の応答は、そのレーンの担当が動いている間に書かない | ユーザーが止まったと信じた担当が作業ツリーへ書き続ける |
| `pause-stopped`: 一時停止のレーンで、停止を確かめた後か、停止の操作もユーザーへの上申も無い時に、動く担当が残らない | 止めたはずの後任が作業ツリーへ書き続ける |
| `judged-once`: 同じレーンが同じ相で同じ原因・同じ詳細（対象と操作）の障害に止まった時、相が変わるまで判断へ上申するのは1回だけ（判断の失敗による再判断は除く） | 判断が状態を変えられない失敗へ再試行や回収のやり直しを選び続け、レーンが閉じないまま判断を繰り返す |
| `progress`: 各レーンに、統括の操作か、判断・上申・一時停止・担当・サービスの次の出来事がある | レーンが誰にも動かされずに止まる |
| `blocking`: レーンの操作は起動の確定や同期の起動を待たない | そのレーンの仕事が終わらず、打ち切りと後任の起動が届かない |

## 陰性対照

`CONTROLS`は、修正を戻すように実物の関数の源を書き換えて差し替え、検査が該当の性質で落ちることを確かめる（`_mutate`）。
反例に2つの修正の取り消しが要る対照は、`ALSO`に併せて戻す書き換えを持つ。
書き換え元が無ければ試験が誤りとして止まるので、対象の関数を変えたら対照も直す。

| 対照 | 戻す修正 | 落ちる性質 |
| --- | --- | --- |
| `key-released-before-harvest` | 仕事が終わった時点で鍵を空ける（`jobs.Jobs._run`） | `one-job` |
| `registration-only-from-create` | 所有登録の照合を作成の結果にだけ添える（`lanes.execute`） | `keep-record` |
| `integrated-retention-released` | 統合済みで回収を保持したレーンを、番号を予約せずに閉じる（`lane_rules._close`） | `keep-record` |
| `unprepared-registration-starts` | 準備未完了の登録も起動の条件にする（`lane_rules.lane_op`） | `start-prepared` |
| `unknown-candidate` | 起動の結果不明で後任の候補を止めず、候補の無い不明も無視する | `pause-reply` |
| `resume-reissues-permit` | 再開で届いた統合許可を別IDで作り直す | `one-id` |
| `slot-by-phase` | 統合の枠を相（INTEGRATING）で数える | `one-permit` |
| `blocking-launch-wait` | 起動中の記録の確定を作用の中で待つ | `blocking` |
| `early-report-dropped` | 起動の記録より先に届いた報告を捨てる | `progress` |
| `undelivered-nudge-dropped` | 再開で未配送の追い指示を捨てる | `progress` |
| `paused-lane-gets-permit` | 一時停止中の承認済みレーンへ統合許可を出す | `pause` |
| `paused-report-advances` | 一時停止中の報告で相を進める | `pause` |
| `paused-successor-runs` | 一時停止で、記録した担当の終了だけを見て停止済みとする | `pause-stopped` |
| `unregistered-end-dropped` | 起動の記録前に読んだ担当のturnの終了を捨てる | `progress` |
| `escalated-end-dropped` | 上申中のturnの終了で続行を持ち越さない | `progress` |
| `blocking-handoff-start` | 引き継ぎを同期の`start`で行う | `blocking` |
| `pause-reply-before-stop` | 一時停止の処置を停止の確認の前に成功として応答する | `pause-reply` |
| `paused-stop-failure-judged` | 一時停止中の停止の失敗を判断へ回し、判断の再試行で一時停止を解く（`Work.stall`の一時停止の上申も併せて戻す） | `pause` |
| `stall-judged-again` | 判断の処置の後の同じ止まり方を再び判断へ回す（`Work.stall`）。担当が採用済みのWIを処置済みと認めない回収（`lanes._disposition`）も併せて戻す | `judged-once` |

## 欠陥と検証の誤りの区別

反例は手順の名前の列（例: `lane-01.start_worker[unknown_candidate,continue]->unconfirmed`）である。
各手順が実際のagents_serverと担当で起こりうるかを確かめ、起こらない手順があれば偽物（`Server`）か担当の振る舞い（`_reports`）か`_progress`の誤りとして直す。
全て起こりうれば欠陥として`agent-basics:bugfix`に従う。

## 追従

- 対象を変えた時は`agent-basics:formal-verification/references/maintain-check.md`「追従の手順」に従い、全量を実行して陰性対照が元の性質で落ちることを確かめる。
- 新しい外部の結果や障害の経路を足した時は、`Server`の選択肢か`_successors`の出来事に加える。
  手順にしない待ちの中の順序は列挙されない。
- 確かめた後にだけ`uv run --frozen pyfltr verification-sync --update .claude/skills/lane-machine-interleavings/SKILL.md`で記録を進める。

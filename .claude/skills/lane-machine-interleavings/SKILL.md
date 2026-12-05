---
verified-digest: 34e79e339bf66c2636c2e87896e64e2f501f6f992082a46ac9739cb701fa29b6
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
偽るのはagents_serverとWIキューの応答だけで、要求IDと配送IDの記録は実物と同じく冪等にする。
作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

```bash
cd <dotfilesのworktree> && AGENT_TOOLKIT_LANE_MACHINE_INTERLEAVINGS=all uv run --frozen pytest -n 0 -s -o addopts='' -p no:cacheprovider --timeout 1500 agent-toolkit/agent_toolkit/_atk/loop/lane_interleaving_test.py
```

- 変数が無い時は小さい予算（`BUDGETS["ci"]`）で4シナリオと全ての陰性対照を通常の試験（`make test`、CI）で実行する（合計約12秒）。
- 全量（`BUDGETS["all"]`）は約3分かかり、到達した遷移が`REACHED`を含むことも確かめる。
- 出力はシナリオごとの到達状態数、回収の結果、到達した遷移の一覧、陰性対照ごとの最短の反例（手順の列）である。

## 対応と前提

| 外部の出来事（非決定の選択肢） | 実際のコード |
| --- | --- |
| 新規起動: started、pending、unknown（担当あり・なし）、refused | `launches.ensure`、`atk agents start-submit`・`start-status` |
| 引き継ぎ: started、pending、unknown（後任の候補あり・なし）、failed | `launches.handoff`、要求ID`handoff-<前任>`の`start-submit`と記録。同期の`start`は統括を待たせるので`blocking`とする |
| 起動中の記録の確定と、起動待ちの期限（`LAUNCH_WAIT_SECONDS`）の経過 | `lane_rules._pending` |
| 配送: 受理、受理済みで結果不明、未受理で結果不明、未配送 | `lanes._send`、`send_message`の`delivery_id` |
| 停止: `kill`で終了、`kill`の後も稼働中 | `lanes._stop`（終了を作用の中で待たず、稼働中なら失敗として次の周期で止め直す） |
| 統括の停止（各作用の外部の効果の後、結果の記録の前） | 同じ`lane_op`の再実行 |
| 担当の報告（plan_ready、integration_ready、integrated、blocked） | `LaneReported` |
| 担当の報告の無いturnの終了（待機記録にcompletedの行）と会話の消失（行は残らない） | `sessions.ended`の読み位置、`sessions.gone`、`held_ends` |
| runnerが待機記録を読み位置から読む周期と、会話の状態を照会する周期 | `runner._lanes` |
| 判断（accept・abandon、retry・ask_user・abandon_lane）とユーザーの再開・打ち切り・一時停止 | `JudgmentFinished`、`RequestReceived` |

- シナリオは起動前のレーン（`launch`）、実装中で担当が終わりうるレーン（`handoff`）、同じリポジトリで統合を承認済みの2レーン（`permits`）、一時停止して停止に再試行の上限まで失敗したレーン（`paused`）である。
- 予算は障害（起動・配送の不明、担当のturnの終了と会話の消失、統括の停止、停止後も稼働中の担当、blockedや統合先が含まない報告）の回数とユーザーの要求の回数で、全量は2回と1回（`permits`は1回と1回）である。
- 状態の同一視は、配送IDと会話IDの名前を出現順に付け替え、時刻と世代番号を除いた写しで行う。
- 範囲の外: 相の期限超過の判断、選定、ユーザーの伝言、レーンの作成とリース、`runner`のスレッドと、記録と読み位置の書き込みの間の停止。
  `runner`が起動中のレーンを同じ周期で照会し直さないことは`runner.py`の`deferred`が担い、引き継ぎの応答の保留中に別レーンへ配送し打ち切りを受けることは`lane_effects_test.py`が確かめる。

## 性質と害

| 性質 | 破れた時の害 |
| --- | --- |
| `one-id`: 同じ担当への同じ論理の指示（実装開始、同じHEADの統合許可）は1つの配送IDだけ | 統合許可が重なり、担当が同じ統合を2回行う |
| `one-permit`: 同じリポジトリで統合許可を受けたか受けた可能性がある担当のレーンは1つ | 2つの担当が同じ統合先へ並行して書く |
| `stopped-before-return`: WIを受付へ返す時、そのレーンの担当は全て止まっている | 返したWIを別のレーンが取り、止まっていない担当と重なる |
| `one-worker`: レーンで動く担当は1人 | 同じ作業ツリーへ2人が書く |
| `pause`: ユーザーが一時停止したレーンは、ユーザーの再開か打ち切りまで一時停止の上申にとどまる | ユーザーの一時停止が黙って解ける |
| `pause-reply`: 一時停止の成功の応答は、そのレーンの担当が動いている間に書かない | ユーザーが止まったと信じた担当が作業ツリーへ書き続ける |
| `pause-stopped`: 一時停止のレーンで、停止を確かめた後か、停止の操作もユーザーへの上申も無い時に、動く担当が残らない | 止めたはずの後任が作業ツリーへ書き続ける |
| `progress`: 各レーンに、統括の操作か、判断・上申・一時停止・担当・サービスの次の出来事がある | レーンが誰にも動かされずに止まる |
| `blocking`: 作用は統括のスレッドで待たない | 1レーンの起動待ちで全レーンの報告と打ち切りが止まる |

## 陰性対照

`CONTROLS`は、修正を戻すように実物の関数の源を書き換えて差し替え、検査が該当の性質で落ちることを確かめる（`_mutate`）。
書き換え元が無ければ試験が誤りとして止まるので、対象の関数を変えたら対照も直す。

| 対照 | 戻す修正 | 落ちる性質 |
| --- | --- | --- |
| `unknown-candidate` | 起動の結果不明で後任の候補を止めず、候補の無い不明も無視する | `stopped-before-return` |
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
| `paused-stop-failure-judged` | 一時停止中の停止の失敗を判断へ回し、判断の再試行で一時停止を解く | `pause` |

## 欠陥と検証の誤りの区別

反例は手順の名前の列（例: `lane-01.start_worker[unknown_candidate,continue]->unconfirmed`）である。
各手順が実際のagents_serverと担当で起こりうるかを確かめ、起こらない手順があれば偽物（`Server`）か担当の振る舞い（`_reports`）か`_progress`の誤りとして直す。
全て起こりうれば欠陥として`agent-basics:bugfix`に従う。

## 追従

- 対象を変えた時は`agent-basics:formal-verification/references/maintain-check.md`「追従の手順」に従い、全量を実行して陰性対照が元の性質で落ちることを確かめる。
- 新しい外部の結果や障害の経路を足した時は、`Server`の選択肢か`_successors`の出来事に加える。
  手順にしない待ちの中の順序は列挙されない。
- 確かめた後にだけ`uv run --frozen pyfltr verification-sync --update .claude/skills/lane-machine-interleavings/SKILL.md`で記録を進める。

---
verified-digest: 05d404b2438c81ff5f737e3f83df464738571594f6d5b8d99d7026db40b9bb09
name: process-loop-supervisor-interleavings
user-invocable: false
description: >
  process-loopのスーパーバイザーの点検（`agent-toolkit/agent_toolkit/_atk/loop/supervisor.py`・`supervisor_inbox.py`・
  `supervisor_audit.py`・`supervisor_records.py`・`supervisor_payg.py`・`supervisor_streaks.py`）の起動、照会、待ち、交代、停止、
  監査役の扱いと、定期の仕事の順序・期日・再通知（`periodic.py`）を変える時と、それらへ触れた変更を検査せずに統合した後に、外部の操作の失敗・会話の出来事・時間の経過の全ての組で、
  異常終了、止まり続け、会話の二重起動、停止要求の無視、終了の取りこぼしが起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/loop/periodic.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_audit.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_inbox.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_payg.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_records.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_streaks.py
---

# スーパーバイザーの点検の網羅検査

このスキルが扱う網羅検査は、agents_serverの操作がどこで失敗しても、process-loopが異常終了せず、止まり続けず、停止要求に従うことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py`は、実際の`Supervisor.step`を動かす有界の網羅検査である。
agents_serverだけを、操作ごとに結果を選べる代用（`_World`）に置き換える。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

dotfilesの作業ツリーのルートで実行する。

```bash
AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS=all uv run --frozen pytest -v -s -n 0 -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py
```

- 変数がないときは`short`だけを通常の試験（`make test`、CI）で実行し、`wide`と`deep`を`skip`にする。
- 出力は、範囲、到達した状態と点検の数、所要、外部の操作の結果の分布である。
  失敗したときは、破れた性質ごとに最も短い反例を、点検ごとの経過時間・出来事・外部の操作の結果の列で示す。

## 対応と前提

1手順は、時間の経過、出来事を最大1つ、点検1回（`Supervisor.step`）の順に進む。

| 対象 | 列挙する値 | 実際のコード |
| --- | --- | --- |
| 時間の経過 | 30秒、30分余り、1時間余り | 点検の間隔、起動の待ち、監査役の間隔 |
| 出来事 | なし、担当の終了、会話のturnの完了・失敗、待つ上限と待たない上限による失敗、会話の中の解除待ち（残り10分・1時間） | 待機記録の行と、`atk agents show`の状態 |
| 起動 | 成功、確定待ち（会話が動く場合と動かない場合）、失敗、利用枠の不足、接続拒否、起動した後の応答の消失。受付に記録の無い監査役の起動では、従量課金の指定（`payg_only_engines`）を受け取る | `Operations.start` |
| 照会 | 成功、照会不能（`UNREACHABLE`） | `Operations.info` |
| 送信 | 受理、失敗、時間切れ、配送の失敗の確定 | `Operations.send` |
| 起こし | 受理、確定未配送（同じ宛先へ再試行する失敗または後任へ交代する拒否）、応答喪失（受理した場合と受理が分からない場合） | `Operations.send_wake` |
| 配送の照会 | 宛先と配送IDが一致する受理、その組の未確定と照会不能 | `Operations.wake_status` |
| 失敗のUWI | 保存・終了の成功と失敗 | `Operations.open_failure`・`Operations.close_failure` |
| 前任の解放 | 解放済み、前任が実行中か書き込みが残り未解放 | `Operations.release_predecessor` |

- 範囲は、点検の回数と、出来事と成功以外の結果を合わせた数の上限で決める。
  従量課金を使える場合と使えない場合を別に調べる。
- 同じ振る舞いをする状態は、時刻を今からの差に直して1つにまとめる（`_fingerprint`）。
- 前提:
  - 点検は1つのプロセスが逐次に行う（`run.lock`）。
  - 状態の保存は省く。
    保存の前後で落ちたときの復帰は`supervisor_delivery_test.py`が確かめる。
  - 伝言の受付、配布物の更新、レーン、負荷の告知は起こさない。
  - private-notesを渡さない（`box=None`）ため、オーケストレーターが投入したUWIへの回答の判定と項目化は列挙しない。
    `supervisor_uwi_test.py`は代用の操作（`FakeOps`）で、回答の項目が次のturnの区切りで1回だけ送られること、交代した後任へ送られること、待機記録を外す保存の失敗で重ねないことを、送信の回数で確かめる。
    `supervisor_uwi_pull_test.py`は実Gitの複製で既存の受付の取得を通る取り込みを確かめ、送信は同じ代用で数える。
    回答の項目を実行中のturnへの追送に載せないことは、同じ`supervisor_uwi_test.py`の`test_an_answer_rides_only_the_turn_boundary_and_a_lost_steer_reply_does_not_repeat_it`が、結果の保留中・期限超過・定期仕事の期日で起きた追送に回答を混ぜないことで確かめる。
    回答の項目を追送の期限判定に数えないこと（`supervisor_records.boundary_only`）は、`test_an_overdue_answer_alone_does_not_steer_an_end_before_its_own_deadline`が、古い回答だけでは期限前の担当の終了を追送しないことで確かめる（上の3契機の試験ではこの誤りを検出できない）。
    配送の受理（宛先と配送IDの照合）はUWIに固有でなく、本書の網羅検査と`supervisor_delivery_test.py`の起こしの扱いで確かめる。
  - 点検には待機記録へ載った行を与え、`root.json`と`<スーパーバイザーの会話ID>.json`の2つの待機（`runner.py`）は扱わない。
    その回収と起動の抑止は`_agents_server/process_loop_writer_test.py`で確かめる。
  - 与える担当の終了の行は現行の`end:`の鍵を持つ行で、旧形式の行を終了と見なさないことはモデルの外である。
    鍵で終了を見分け、終了以外の行では読み位置だけを進めることは`supervisor_test.py`の`test_rows_other_than_turn_ends_only_advance_the_read_position`が確かめる。
  - キューの再判定に添える処理量の集計（`Operations.throughput_shortfall`）は、本番の実装が失敗を行として返して例外を出さないため、代用は空を返す。
  - `runner_test.py`は起動と送信の入口が起動確認を呼ぶこと、および`test_release_requires_formal_end_and_successful_stop_or_a_durable_stop`で前任の解放前に起動確認を呼ぶことを確かめる。
    受付世代が無い状態の照会は実CLIがローカル記録を読み、点検が起動確認と送信をこの順で呼ぶことを代用で確かめる。
    新しい管理サービスの実起動や実配送の成功は、この試験では確かめない。
  - 起動が未確定の間に終わった会話の行が、確定の前に担当の終了として届く順序は違反としない。
    確定したときに残っている項目を除くことだけを確かめる。
  - 従量課金の可否（`payg_launch.available`）は工程によらず同じ値を返す。
    監査役が自身の工程（`review`）で照会することは`supervisor_audit_test.py`が確かめる。
  - 代用は見限った起動の鍵も受付に記録を残すため、見限った鍵の照会が新しい起動になる順序は現れない。
    その照会に従量課金を指定しないことは`supervisor_audit_test.py`の`test_abandoned_audit_query_does_not_use_payg`が確かめる。
  - 従量課金の指定を受けたagents_serverが従量課金の巡だけで監査役を起動し、結果がオーケストレーターへ届くことはモデルの外である。
    `_agents_server/process_loop_quota_test.py`の`test_audit_runs_on_payg_while_claude_is_weekly_limited`が実際のagents_server（偽のbackend）で確かめる。

## 性質と害

性質は`docs/development/design-process-loop-llm-orchestrator.md`の「構成」と、2026年12月9日・10日・11日の障害から導いた。

| 性質 | 破れたときの害 |
| --- | --- |
| 性質1: 点検が想定外の例外を出さない | スーパーバイザーが異常終了し、端末で動かすときは復旧しない |
| 性質2: 動く会話は、今のオーケストレーターか監査役、または結果を確かめ続ける起動のどれかに当たる | 2つのオーケストレーターが並行してWIを処理し、利用枠も二重に使う |
| 性質3: 起動が確定したオーケストレーターと監査役の終了を、担当の終了の項目に残さない | オーケストレーターが無関係な終了の処置に利用枠を使う |
| 性質4: 取り込んだ監査役の終了を、監査の終了として受け取る | 数秒で失敗した監査役を1時間待ち、理由も失う |
| 性質5: 担当の終了は、届くまで項目に残る | 終わった担当の成果が検収されず、レーンが止まる |
| 性質6: モデルのturnが進む間と1回目の照会の失敗を除き、停止要求に次の点検で従う | 止めたつもりのprocess-loopが後任を起動し続ける |
| 性質7: 外部の操作が成功するようになれば、4時間以内に動くオーケストレーターへ項目が届く | 原因が消えた後もprocess-loopが止まり続ける |
| 性質8: 従量課金で起動できる間は、使える候補がないとして待たない | 予算が残るのに週次の解除まで止まる |
| 性質9: 保留中の担当終了の行を含む送信を受理せず、同じ担当終了の行を起こしで二重受理しない | 前任か後任が同じ項目に重ねて着手する |
| 性質10: 列挙した交代理由で、スーパーバイザーが起こしを保留したことのある前任を解放するまで後任を起動しない | 前任と後任が同時に書き込む |
| 性質11: 受付に記録の無い監査役の起動へ渡す従量課金の指定は、その時点の`supervisor_payg.usable`（監査役の工程）と一致する | 週次枠が尽きた間に監査役が毎回上限で失敗して監査が欠けるか、予算が尽きたか拒否された従量課金で監査役を起動する |

性質2は、停止の上限による休止の間の、失敗したとみなした会話を除く。
性質7の「成功するようになれば」は、以後の外部の操作がすべて成功し、動く会話のturnが点検ごとに終わることを指す。
性質8は、5時間枠など解除を待つ上限を含まない（従量課金より待ちを優先する仕様のため）。

性質9は待機記録の担当終了の行の受理を数え、受理に至らない送信試行は判定しない。
ユーザーの伝言、取消・置換と、応答喪失後の受理や未配送の証拠を使う再開は`supervisor_delivery_test.py`が確かめる。
網羅モデルで照会から判明するのは受理だけで、未配送の確定はモデル外である。
実managerが送出前の拒否を記録し、再起動したスーパーバイザーが再試行する対照は `process_loop_scope_test.py::test_manager_receipt_controls_which_pending_wake_can_be_retried` にある。
別の宛先・未知の配送IDの照会で保留を解かない対照は `process_loop_scope_test.py::test_wake_checks_the_existing_receipt_without_sending_again` にある。
CLIの確定未配送と判定不能を区別できることは `runner_test.py` が確かめる。
性質10の列挙にない交代理由は、自主交代、配布物の更新、コンテキスト上限である。
これらの契機は`supervisor_test.py`、自主交代と解放確認を組み合わせた対照は`supervisor_delivery_test.py`が確かめる。

## 範囲と結果

2026年12月13日、起こしの配送IDに試行識別子を加えた後、Linuxで全範囲を実行した（6件、892秒）。
性質1〜11に違反はなく、点検回数は下記の解除待ちの変更後と各範囲で一致した。
試行の照合と台帳の保存失敗はモデルの外で、`supervisor_delivery_test.py`と`process_loop_scope_test.py`が確かめる。

2026年12月13日、解除までの長さで交代を分けた後、Linuxで全範囲を実行した。
初回の`wide`で性質7の反例が出た。
起こしの応答を失い、次の点検で受理と長い解除待ちを確認すると、前任を解放できず追送も止まった。
解放の確認が必要な間は早期の交代に入らないよう直した。
再検査では性質1〜11の違反はなかった。
従量課金なし・ありの順に点検回数を示す。

- `short`: 2,585回・2,561回
- `wide`: 204,379回・203,299回
- `deep`: 809,898回・809,466回

2026年12月11日、Linuxで、実行中の会話へ定期の仕事の単独の起こしを期限で送る変更（期日の判定は`periodic.py`）の後に、commit `2934b60d29`で全範囲を実行し、性質1〜10に違反はなかった。
その後、監査の読み取りだけが使う`periodic.read_observed`で、記録のある仕事の実施時刻が不正なときも未確認にした。
スーパーバイザーが使う`periodic.read`の結果は、正常・欠落・不正な値・壊れたJSONを組み合わせた203通りの入力で`2934b60d29`の`periodic.py`と一致し、この変更だけについては検証の対象の他のファイルが変わらないため、`2934b60d29`の全範囲の結果をそのまま使った。
同日、オーケストレーターが投入したUWIへの回答を項目にする変更（`uwi_answers_queued`を含む）の後に全範囲（6件、567秒）を実行し、違反はなかった。
同日、UWIの回答の項目を実行中のturnへの追送に載せない変更（`_wake`の項目の選択）の後に全範囲（6件、615秒）を実行し、違反はなかった。
同日、この変更へdevelopの`0228c0f7d9`を取り込んだ後にも全範囲（6件、809秒）を実行し、違反はなかった。
同日、その後に回答の項目を追送の期限判定にも数えない変更（`supervisor_records.boundary_only`）の後に全範囲（6件、581秒）を実行し、違反はなかった。
UWIの経路は前提のとおり列挙の外のため、この4回はUWIの変更そのものでなく、周辺の点検の性質1〜10の回帰を確かめたものである。
2026年12月12日、監査役の起動にも従量課金の指定を渡す変更（`supervisor_audit.py`、`supervisor_payg.usable`の工程の引数）の後に、性質11を加えて全範囲（6件、876秒）を実行し、性質1〜11に違反はなかった。
受付に記録の無い監査役の起動の送信のうち従量課金の指定を持つものは、従量課金ありの`short`・`wide`・`deep`で112・11,369・45,275回だった。
実行の後の差分は、コメントと試験の違反名の文言だけである。
その後、`5158e23748`から定期の仕事の案内を分ける変更を取り込んだ。
仕事のキー・順序・間隔と期日の判定は変わらず、案内の文面は性質1〜11の判定に使わない。
取り込み後の`short`と配送・監査の試験が通ったため、`wide`と`deep`は上記の結果を使った。
UWIの回答の配送（次のturnの区切りで1回、追送に載せない、期限判定に数えない、後任・保存の失敗・再起動）は`supervisor_uwi_test.py`と`supervisor_uwi_pull_test.py`が直接確かめる。
この網羅検査は定期の起こしの期限と再通知の間隔そのものは確かめない。
それらは`supervisor_delivery_test.py`と`supervisor_audit_test.py`の定期の試験が直接確かめる。

2026年12月12日、失敗の伝言と不在時のUWIを追加した後、Linuxで全範囲（6件、697秒）を実行し、性質1〜11に違反はなかった。
点検は従量課金なし・ありの順に次の回数を実行した。

- `short`: 2,297回・2,285回
- `wide`: 162,276回・161,764回
- `deep`: 566,739回・566,523回

実際の保存・応答喪失と復旧時の終了は`failure_questions_test.py`で確かめる。

下表は`2934b60d29`の1回の実行の値である（左が従量課金なし、右があり）。

| 範囲 | 点検の回数 | 出来事と失敗の数 | 状態 | 実行した点検 | 所要 |
| --- | --- | --- | --- | --- | --- |
| `short` | 2 | 2 | 254・254 | 2,288・2,276 | 1.0秒・0.6秒 |
| `wide` | 3 | 3 | 8,020・8,017 | 161,070・160,558 | 58.0秒・57.9秒 |
| `deep` | 4 | 2 | 9,239・9,239 | 565,504・565,288 | 220.6秒・212.7秒 |

点検5回・出来事と失敗2個は8分で終わらなかったため範囲に入れない。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `launch-query-uncaught`: `supervisor.Supervisor._query_launch`を、起動の照会の例外を捕まえない版へ差し替える。
  期待する失敗は、通常の範囲（`short`）で本書「性質と害」の性質1・2・5・7が破れることである。
- `stop-ignored`: `supervisor.Supervisor._take_stop`を、停止要求を読まず常に偽を返す版へ差し替える。
  期待する失敗は、`short`で本書「性質と害」の性質6が破れることである。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

過去に複製へ適用し、検査が失敗することを確かめた変異は次のとおりである（性質4・5・8だけが破れる変異は作っていない）。

- 起動の照会の例外を捕まえない: 性質1・2・5・7
- 起動の照会の失敗で試行番号を進める: 性質2
- 待つか起動する途中の停止要求を見ない: 性質6
- 会話の中の解除待ちで停止要求を見ない: 性質6
- 起動の確定前に取り込んだ終了を項目から除かない: 性質3
- 見限った起動から現れた会話を記録しない: 性質3（`wide`だけで失敗する）
- 監査役の起動に従量課金の指定を渡さない: 性質11（`wide`だけで失敗する。`short`では監査役の起動が停止要求と回復を試す分岐の中だけで起き、性質の判定に入らない）
- 起動の待ちを終えない: 性質7

## 欠陥と検証の誤りの区別

反例の各手順が実際のagents_serverで起こりうるかを確かめる。
起こらない手順があれば`_World`か`_events`の誤りとして直し、すべて起こりうれば`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
性質を変えるのは、設計資料か試験に意図した契約の変更の根拠がある場合だけにする。
作成時には、性質8が解除を待つ上限にも当たって失敗し、仕様に合わせて性質の側を直した。

## 追従

- `periodic_notices.py`の題名・操作説明だけの変更は、`supervisor_delivery_test.py`と`supervisor_test.py`で配送と案内を確かめる。
  差分と試験から、仕事のキー・順序、期日、組み立て、配送の動作が変わらないと示せる場合だけ、網羅検査と記録の更新は不要とする。
  期日計算、状態遷移、網羅検査を移すときは移動先も`verifies`に含める。

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  確かめた後にだけ、`uv run --frozen pyfltr verification-sync --update .claude/skills/process-loop-supervisor-interleavings/SKILL.md`で記録を進める。
- 新しい外部の操作か待ちを足したときは、`_World`の結果の選択肢か`_events`へ加える。
  点検の間隔を空ける値を`State`の外に持たせたときは、枝の間で混ざらないよう`_Explorer._step`で初期値へ戻す。

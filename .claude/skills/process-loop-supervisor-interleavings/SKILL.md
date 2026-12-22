---
verified-digest: e65340339bb11ef181220b3860722b2fa706ebc1cdc965cf7f8edc84f105d50f
name: process-loop-supervisor-interleavings
user-invocable: false
description: >
  process-loopのスーパーバイザーの点検（`agent-toolkit/agent_toolkit/_atk/loop/supervisor.py`・`supervisor_commands.py`・`supervisor_inbox.py`・
  `supervisor_audit.py`・`audit_requests.py`・`supervisor_records.py`・`supervisor_payg.py`・`supervisor_limits.py`・`supervisor_budget.py`・
  `supervisor_streaks.py`）の起動、照会、待ち、交代、停止、
  監査役と終了待ちの扱い（`drain.py`・`supervisor_drain.py`）と、定期の仕事の順序・期日・コマンドの実行と結果の受け渡し・再通知（`periodic.py`）を変える時と、それらへ触れた変更を検査せずに統合した後に、外部の操作の失敗・会話の出来事・時間の経過の全ての組で、
  異常終了、止まり続け、会話の二重起動、停止要求の無視、終了の取りこぼしが起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_atk/loop/audit_requests.py
  - agent-toolkit/agent_toolkit/_atk/loop/drain.py
  - agent-toolkit/agent_toolkit/_atk/loop/merge_wait.py
  - agent-toolkit/agent_toolkit/_atk/loop/periodic.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_audit.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_budget.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_commands.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_drain.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_handoff.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_inbox.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_limits.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_lines.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_payg.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_records.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_streaks.py
  - agent-toolkit/agent_toolkit/_atk/loop/supervisor_wakes.py
  - agent-toolkit/agent_toolkit/_testing/supervisor_explorer_support.py
  - agent-toolkit/agent_toolkit/_testing/supervisor_world_support.py
---

# スーパーバイザーの点検の網羅検査

このスキルが扱う網羅検査は、agents_serverの操作がどこで失敗しても、process-loopが異常終了せず、止まり続けず、停止要求に従うことを確かめるためにある。

`agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py`は、実際の`Supervisor.step`を動かす有界の網羅検査である。
agents_serverの操作は結果を選べる代用（`World`）にし、工程の候補列、従量課金の可否、利用枠の観測も合成データに置き換える。
代用と出来事は`agent-toolkit/agent_toolkit/_testing/supervisor_world_support.py`、列挙と性質1〜13の判定は同じ場所の`supervisor_explorer_support.py`にある。
終了待ちの性質15〜17の判定・変異・範囲は試験ファイルにある。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

dotfilesの作業ツリーのルートで実行する。
モデルに選択肢か状態を足した時は、全範囲の前に`short`を実行し、従量課金なし・ありのどちらか一方でも点検の回数が同じ設定の直前の記録の1.5倍を超えていたら、調べる組を減らせるかを比べてから全範囲を実行する。

```bash
AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS=all uv run --frozen pytest -v -s -n 0 -p no:cacheprovider agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py
```

- 変数がないときは全体の範囲から`short`を実行し、`wide`・`deep`・`failures`を`skip`にする。
- `test_draining_place_stops_exactly_when_the_work_is_done`は、到達した状態ごとに終了待ちにし、担当が残る場合と残らない場合、途中の解除、点検ごとの保存と読み直しを試す。
  `short`と`failures`は、終了待ちの最初の点検で外部の操作の1つが失敗する場合も全て調べ、`deep`は調べない。
- `test_sequences_from_caller_only_wait_check_candidate_recovery`は範囲の指定とは別に毎回実行する。
  呼出元の除外だけで待っている状態を初期値とし、2点検分の候補復帰の有無と起動の結果を列挙する。
- 出力は、範囲、到達した状態と点検の数、所要、外部の操作の結果の分布である。
  失敗したときは、破れた性質ごとに最も短い反例を、点検ごとの経過時間・出来事・外部の操作の結果の列で示す。

## 対応と前提

1手順は、時間の経過、出来事を最大1つ、点検1回（`Supervisor.step`）の順に進む。

| 対象 | 列挙する値 | 実際のコード |
| --- | --- | --- |
| 時間の経過 | 30秒、30分余り、1時間余り | 点検の間隔、起動の待ち、監査役の間隔 |
| 出来事 | なし、担当の失敗（すぐに起こす）、担当の正常な終了（期限まで他の契機を待つ）、会話のturnの完了・失敗、待つ上限と待たない上限による失敗、会話の中の解除待ち（残り10分・1時間）、呼出元の除外だけで待つ間に他の候補が復帰 | 待機記録の行、`atk agents show`の状態、工程の候補列 |
| 起動 | 成功、確定待ち（会話が動く場合と動かない場合）、失敗、利用枠の不足、呼出元の除外だけで候補なし、接続拒否、起動した後の応答の消失。受付に記録の無い監査役の起動では、従量課金の指定（`payg_only_engines`）を受け取る | `Operations.start` |
| 照会 | 成功（会話の接続は、起動の最初の要求がClaudeの従量課金を指定していれば`payg`、なければ`subscription`）、照会不能（`UNREACHABLE`） | `Operations.info` |
| 送信 | 受理、失敗、時間切れ、配送の失敗の確定 | `Operations.send` |
| 起こし | 受理、確定未配送（同じ宛先へ再試行する失敗または後任へ交代する拒否）、応答喪失（受理した場合と受理が分からない場合） | `Operations.send_wake` |
| 配送の照会 | 宛先と配送IDが一致する受理、その組の未確定と照会不能、解放した宛先に対する永久の未確定 | `Operations.wake_status` |
| 失敗のUWI | 保存・終了の成功と失敗 | `Operations.open_failure`・`Operations.close_failure` |
| 定期の仕事のコマンド | 起動の成功と失敗。結果は、渡すものなし、渡す、実行中、結果を残さず消失 | `Operations.start_command`・`Operations.command_result` |
| 別の場所の監査 | なし、この場所を点検中、照会不能 | `Operations.audit_remotes` |
| 残る仕事の照会と、サービスの無効化 | 照会は担当の有無と照会不能、無効化は成功と失敗 | `Operations.drain_remains`・`Operations.disable_service` |
| 前任の解放 | 解放済み、前任が実行中か書き込みが残り未解放 | `Operations.release_predecessor` |

- 範囲は、点検の回数と、出来事と成功以外の結果を合わせた数の上限で決める。
  従量課金を使える場合と使えない場合を別に調べる。
  出来事だけで上限を超える枝は実行せず、上限に達したら同じ点検の別の結果を追加しない。
  `Choices.alternatives`は選択済みの先頭部分を保ち、後ろの成功を1つだけ別の結果に換えるため、合計は必ず1つ増える。
  省くのは従来も性質の判定と次の列への追加の前に捨てていた上限外の枝だけである。
  範囲内の全ての列と到達状態を保ち、停止・回復・交代の追加点検や候補復帰と送信期限の専用試験には上限を加えないため、性質1〜14の判定は変わらない。
- 同じ振る舞いをする状態は、時刻を今からの差に直して1つにまとめる（`fingerprint`）。
- 前提:
  - 点検は1つのプロセスが逐次に行う（`run.lock`）。
  - 状態の保存は省く。
    保存の前後で落ちたときの復帰は`supervisor_delivery_test.py`が確かめる。
  - 伝言の受付、配布物の更新、レーン、負荷の告知は起こさない。
  - private-notesを渡さない（`box=None`）ため、オーケストレーターが投入したUWIへの回答の判定と項目化は列挙しない。
    UWIの回答の取り込みと送信は`supervisor_uwi_test.py`と`supervisor_uwi_pull_test.py`で確かめる。
    配送の受理（宛先と配送IDの照合）はUWIに固有でなく、本書の網羅検査と`supervisor_delivery_test.py`の起こしの扱いで確かめる。
  - 点検には待機記録へ載った行を与え、`root.json`と`<スーパーバイザーの会話ID>.json`の2つの待機（`runner.py`）は扱わない。
    その回収と起動の抑止は`_agents_server/process_loop_writer_test.py`で確かめる。
  - コマンドで進める定期の仕事は、どれも同じ処理で動くため、`queue`だけを代表として動かす。
    未割当のマージ用AWIが30分を超えたら、定期の仕事と同じコマンドを前倒しして、現在も未割当の場合に急ぐ伝言として届ける。
    進行中のturnには滞留の知らせだけを送信キューへ渡し、定期の配達時刻や公開の締切を進めない。
    定期の伝言と同じ送信にまとめる場合も、滞留の知らせを含む送信は配送IDを保存する。
    再起動後は最初に受理を照会する。
    成否が不明な場合は同じ配送IDの予約に従って再提出し、受理の前後の中断を合成試験で区別する。
    観測の途絶、再起動、前倒しの再試行と重複抑止は `merge_wait_test.py` と `supervisor_commands_test.py` の合成時刻で確かめる。
    キューの直近の集計成功値と時刻は伝言の表示にだけ使うため、状態を区別する鍵から外す。
    配送しない回の成功、再起動、連続失敗、復旧は`supervisor_notices_test.py`で確かめる。
    仕事ごとの渡す条件は`periodic_commands_test.py`、実際の子プロセスの結果の受け取りは`runner_test.py`で確かめる。
  - 実施の記録（`periodic.json`）は状態の外にあり枝の間で混ざるため、`World`に持たせる。
  - 管理サービスの起動し直しは代用の外にあり、`runner_test.py`が起動・送信・前任の破棄での起動確認を確かめる。
    状態照会はローカル記録を読み、受付世代がないときの点検も同じ試験ファイルで確かめる。
  - 起動が未確定の間に終わった会話の行が、確定の前に担当の終了として届く順序は違反としない。
    確定したときに残っている項目を除くことだけを確かめる。
  - 候補を再点検できる時間が経過した点検で、他エンジンの候補が復帰した場合は起動を試す（性質12）。
    候補列と起動の返却は別々に代用し、実行環境の設定や利用枠へはアクセスしない。
    取得失敗時の観測の保持と、候補が消えた観測の保存・再起動は、列挙の範囲に含めない。
    `supervisor_usage_wait_test.py`の`test_candidate_absence_is_saved_but_failed_reads_keep_the_last_observation`で直接確かめる。
  - 従量課金の可否（`payg_launch.available`）は工程によらず同じ値を返す。
    監査役が自身の工程（`review`）で照会することは`supervisor_audit_test.py`が確かめる。
  - サブスクリプションの上限の観測（`supervisor_limits.observed_reset`）は、従量課金ありでは常に到達、なしでは常に未到達を返す。
    停止の原因の判定と通知の有無は`supervisor_limits_test.py`と`_agents_server/process_loop_quota_test.py`が確かめる。
  - 代用は見限った起動の鍵も受付に記録を残すため、見限った鍵の照会が新しい起動になる順序は現れない。
    その照会に従量課金を指定しないことは`supervisor_audit_test.py`の`test_abandoned_audit_query_does_not_use_payg`が確かめる。
  - 従量課金の指定を受けたagents_serverが従量課金の巡だけで監査役を起動し、結果がオーケストレーターへ届くことはモデルの外である。
    `_agents_server/process_loop_quota_test.py`の`test_audit_runs_on_payg_while_claude_is_weekly_limited`が実際のagents_server（偽のbackend）で確かめる。

## 性質と害

性質は`docs/development/design-process-loop.md`と、2026年12月9日・10日・11日の障害から導いた。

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
| 性質9: 保留中の担当終了の行を同じ宛先へ二重に届けず、退いた宛先への確証待ちだった行は注記を添えて今のオーケストレーターへ1回だけ届ける | 同じ宛先が重ねて着手するか、退いた宛先の未確定項目が注記なしまたは届かないまま残る |
| 性質10: 列挙した交代では、スーパーバイザーが起こしを保留したことのある前任を解放するまで後任を起動しない | 前任と後任が同時に書き込む |
| 性質11: 受付に記録の無い監査役の起動へ渡す従量課金の指定は、その時点の`supervisor_payg.usable`（監査役の工程）と一致する | 週次枠が尽きた間に監査役が毎回上限で失敗して監査が欠けるか、予算が尽きたか拒否された従量課金で監査役を起動する |
| 性質12: 候補を再点検する回で他の候補が復帰したら、期限前でも後任の起動を試す | 使える別の候補が戻った後も週次上限の解除まで巡回が止まる |
| 性質13: 定期の仕事のコマンドを重ねて動かさず、渡すと決まった結果は届くまで項目に残り、渡すものがない結果を項目にしない | CI失敗や未公開の変更に誰も気付かないか、判断の要らない仕事でオーケストレーターの費用を使う |
| 性質14: 今の宛先が実行中でなく、未確定か送信前の失敗が900秒続けば、交代して後任へ項目を渡す | 終わった担当の成果がいつまでも届かず、WIの処理が止まる |
| 性質15: 終了待ちの間は、監査役と新しい作業を生む定期コマンドを始めない | 止めるはずの場所の仕事が増え続ける |
| 性質16: 担当が残る間と、残る仕事を照会できない間は止まらない | 仕掛かりの仕事と担当の結果を失う |
| 性質17: 残る仕事がなくなれば、サービスを無効にし、オーケストレーターを残さずに止まる。解除の後は止まらず通常の巡回に戻る | 止まらずに利用枠を使い続けるか、PCの再起動で動き出すか、再開したつもりの場所が止まる |

性質2は、停止の上限による休止の間の、失敗したとみなした会話を除く。
性質7の「成功するようになれば」は、以後の外部の操作がすべて成功し、動く会話のturnが点検ごとに終わることを指す。
性質8は、5時間枠など解除を待つ上限を含まない（従量課金より待ちを優先する仕様のため）。

ユーザーの伝言、取消・置換と、応答喪失後の受理や未配送の証拠を使う再開は`supervisor_delivery_test.py`が確かめる。
網羅モデルで照会から判明するのは受理だけで、未配送の確定はモデル外である。
性質10の列挙にない交代理由は、自主交代、配布物の更新、コンテキスト上限である。

## 範囲と結果

2026年12月22日、停止を求められた時に、結果を保留したオーケストレーターと上限の解除を待つオーケストレーターを止めてから終わるようにした（WI 20261222-114312-002）。
Linuxで全範囲47件が成功し、変異9件を検出した。
点検回数は従量課金なし・ありの順に、`short`が6046・5916回、`wide`が515026・503049回、`deep`が668891・663581回で、終了待ちは直前と同じだった。
結果の保留は代用が起こさないため、`supervisor_delivery_test.py`の`test_stop_ends_an_orchestrator_that_keeps_resuming_its_turn`が直接確かめる。

2026年12月22日、下の2つの変更（終了待ちと、WI 20261222-101825-001の待機記録・伝言・状態の読み取り）を合わせた。
Linuxで通常範囲39件が成功した。

2026年12月22日、終了待ちへ設計記録の移設を合わせた。
変更はdocstringのみで、それを除いた構文木が同じため、Linuxで通常範囲39件と変異9件の検出を確かめ、拡張の8件は直前の全範囲の結果を使った。

2026年12月22日、終了待ちと別の場所の監査による見送りを合わせた。
Linuxで全範囲47件が成功し、変異9件を検出した。
既存の点検回数は見送りを加えた直後と一致し、終了待ちは従量課金なし・ありの順に`short`が5668・5668回、`failures`が39912・38727回、`deep`が67219・66305回だった。

2026年12月22日、待機記録の作り直し、受理を確かめている伝言の取り消しと置き換え、状態を読めない時の扱い、引き継ぎの読み取りを変えた（WI 20261222-101825-001）。
代用（`_World`）の待機記録は番号が戻らず、伝言の受付と状態の読み取りの失敗も起こさないため、変更はモデルが列挙しない分岐に閉じる。
Linuxで`short`の点検回数の一致（7162回・7032回）と登録済みの変異6件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
各変更は`supervisor_recovery_test.py`・`supervisor_journal_sweep_test.py`・`supervisor_messages_test.py`・`supervisor_handoff_continuity_test.py`が直接確かめる。

2026年12月22日、別の場所の監査による見送りを加えた（WI 20261221-114543-002）。
Linuxで全範囲23件が成功した。
従量課金なし・ありの順に、点検回数は`short`が7162・7032回、`wide`が618808・606831回、`deep`が729251・723941回だった。
見送り後の再試行の個別試験18件も成功し、登録済みの変異6件を検出した。

2026年12月22日、終了待ち（新しい仕事を受け付けず、残る仕事が終わったら止まる状態）と性質15〜17を加え、モデルと探索を`_testing/`へ分けた（WI 20261221-101023-001）。
Linuxで全範囲（29件）を2つに分けて実行し、違反はなかった（既存の23件と終了待ちの`short`2件、終了待ちの残り4件）。
既存の範囲の点検回数は、`short`5513回・5383回、`wide`392405回・382350回、`deep`433542回・429672回で、2026年12月19日の全範囲と一致した。
終了待ちの点検回数は、従量課金なし・ありの順に次のとおり。

- `short`（点検2回・出来事と失敗1個）: 5570回・5570回
- `failures`（点検2回・出来事と失敗2個）: 39036回・37851回
- `deep`（点検3回・出来事と失敗2個）: 64294回・63380回

加えた時に、終了待ちの前に始めた定期コマンドの結果が消えると、終了待ちの間にやり直す欠陥を見つけて直した（`supervisor_commands._collect_command`）。
残る仕事の集め方（`drain_remains.py`）、CLI、レーンと着手の拒否、伝言の受け取り、起動し直しは列挙に含めず、`drain_test.py`と`supervisor_drain_test.py`で直接確かめる。

2026年12月22日、`supervisor_payg.py`のdocstringへ、除外期限が過ぎた時に休止する理由を加えた（WI 20261221-185705-001）。
docstringを除いた構文木が変更前と同じことと、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。

2026年12月22日、`supervisor.py`と`supervisor_records.py`のdocstringが指す設計記録の名前だけを変えた（WI 20261221-185705-001）。
docstringを除いた構文木が変更前と同じことと、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。

2026年12月22日、監査役の`_execution_exhausted`は起動の判定を`_atk/launch_admission_port`へ登録された取得元から受け取る（WI 20261221-185703-001、層の順序の是正）。
判定の結果と使い方は変わらず状態遷移も変わらないため、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は同じレーンの直前の全範囲（23件）の結果を使った。

2026年12月21日、点検の例外、起動と監査役の照会の失敗、失敗の続く理由、定期の仕事のコマンドを起動できない理由を、journal・状態・UWIの題名へ出す前に秘匿値を伏せるようにした（WI 20261221-111923-001）。
変えたのは出力と保存する文字列だけで状態遷移は変わらないため、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
各経路の伏せ字は`failure_redaction_test.py`が直接確かめる。
2026年12月21日、定期の仕事に行う場所（`periodic.Scope`）を持たせ、公開担当の場所でない時は全体で1回でよい仕事を期日にしない判定を`periodic.due_jobs`へ足した（WI 20261221-132149-002）。
スーパーバイザーは`Operations.publishing_place`で照会し、代用（`World`）は公開担当の場所として真を返すので、列挙する状態と点検の組は変わらない。
Linuxで全範囲（23件、852秒）を実行し、違反はなかった。
公開担当でない場所の期日の判定は`periodic_scope_test.py`と`supervisor_delivery_test.py`が直接確かめる。
同日、伏せ字と行う場所の2件を同じレーン（lane-20261218-153034-003）で合成した後に、Linuxで全範囲（23件、1014秒）を再実行し、違反はなかった。
2026年12月21日、交代の理由へ失敗したセッションのエラーの抜粋を加え、通知の文面を直した（WI 20261221-122835-001・20261221-122638-001）。
理由の文字列と文面だけの変更で、交代の条件と状態遷移は変わらない。
Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
抜粋の内容と伏せ字は`runner_test.py`が直接確かめる。
同日、lane-20261218-153034-003へ`develop`（a74d45f825）を取り込んだ後に、Linuxで全範囲（23件、781.68秒）を再実行し、違反はなかった。

2026年12月21日、`supervisor_handoff.py`が後任の起動の依頼に載せる引き継ぎを、長い時だけ冒頭と省いた節の見出しにした（WI 20261218-153034-001）。
変えたのは依頼の本文の組み立てだけで状態遷移は変わらないため、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
長い引き継ぎから処理済みの伝言・未回収の担当・有効な指示へたどれることは`supervisor_handoff_continuity_test.py`が直接確かめる。

2026年12月21日、監査役の返却にある別の場所への依頼を、共有の受付へ保存する処理を加えた（`supervisor_audit.py`・`audit_requests.py`、WI 20261221-111612-001）。
網羅モデルは共有の受付を渡さず、依頼の欄がある返却も出さないため、状態遷移は変わらない。
Linuxで`short`の点検回数の一致（5513回・5383回）と、登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
依頼の保存と配達は`message_box_test.py`で直接確かめる。
上の3件を`develop`で合成した後に、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめた。

次の3件は、上の3件の合成より後に同じレーン（lane-02）で加えた変更で、上の合成の対象に含まれない。

2026年12月21日、統合を待つレーンの集約の候補を起こす伝言へ添える処理を撤去し、相の見出しに`引き渡し完了`を加えた（WI 20261221-163854-001）。
撤去したのは`supervisor_wakes.py`の呼び出し、`supervisor_lines.integration_line`、`Operations.integration_queue`である。
報告済みの内容だけの終了の判定に使う相の見出し（`supervisor_inbox.PHASE_HEADINGS`）は、役割文書に合わせて`引き渡し完了`と`統合完了`にした。
代用（`World`）は集約の候補を返さず、担当の終了もレーンの報告を指さないため、状態遷移は変わらない。
Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。

2026年12月21日、`supervisor_handoff.py`が後任の作業契約へ書く「有効なオーケストレーターの判断」の節を、`judgment lane-reason`の段取りを載せる「この場所の段取り」の節へ置き換えた（WI 20261221-114543-001）。
変えたのは契約の本文だけで状態遷移は変わらないため、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
段取りが交代を越えて1件だけ載ることは`supervisor_messages_test.py`が直接確かめる。

2026年12月22日、同じ節で`judgment.json`の一時的な読み取りの失敗と壊れた内容を分け、壊れた時は別名への退避を先に案内するようにした（WI 20261221-114543-001）。
変えたのは契約の本文だけで状態遷移は変わらないため、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
2つの場合の案内と記録を変えないことは`supervisor_messages_test.py`が直接確かめる。
同じ日に、読めなかった時の案内から「壊れていない」という断定を外し、前任へ残す処理のdocstringから撤去した統合の許可を外した（WI 20261221-114543-001）。
文言だけの変更で、Linuxで`short`の点検回数の一致（5513回・5383回）と登録済みの変異5件の検出を確かめ、`wide`と`deep`は直前の全範囲の結果を使った。

2026年12月19日、成否の分からないまま見限ったオーケストレーターの起動の照会を、見限ってから1時間を過ぎた後は10分ごとに1件ずつ順に行う形へ減らした（`supervisor_handoff.py`・`supervisor_records.py`、WI 20261219-225633-001）。
1時間の後に照会をやめる案は採らない。
やめると、成否の分からないまま動く会話を見失い、オーケストレーターが2つになるためである（`wide`で性質2が破れた）。
Linuxで全範囲の23件が756.15秒で成功し、登録済みの変異5件を全て検出した。
点検の回数は従量課金なし・ありの順に、`short`が5513回・5383回、`wide`が392405回・382350回、`deep`が433542回・429672回だった。

2026年12月19日、キューの集計成功値を伝言に加え、上限外の組を点検前に除いた（WI 20261219-223342-001・20261219-193311-001）。
Linuxで全範囲の23件が786.38秒で成功した（共有枠の待ちを除く。他レーンの試験と一部同時に実行）。
登録済みの変異5件は全て検出した。
変更前の`short`と変更後の`short`の状態数は、ともに従量課金なしで360、ありで354だった。
実行した点検の回数と所要は次のとおり（従量課金なし・ありの順）。

- `short`: 5513回・5383回（3.6秒・3.2秒）
- `wide`: 392408回・382353回（190.1秒・185.2秒）
- `deep`: 433542回・429672回（213.6秒・190.2秒）

2026年12月19日、今の宛先で未確定の項目も回復後に届くことを性質7に含め、性質14を加えた。
Linuxで`short`は7246回・7092回、`wide`は1082647回・1047950回を点検し、違反はなかった（従量課金なし・ありの順）。
`deep`は共有の実行枠を空けるため中断した後、探索を初めから分割して実行した。
点検する親の位置、探索待ちの状態、既に調べた状態と集計を引き継ぎ、両条件を並行して最後まで調べた。
従量課金なしは17975状態・3630417回、ありは17823状態・3517953回で、違反はなかった。
さらに`test_wake_deadline`で送信前の失敗と未確定、899秒と900秒、従量課金の可否、途中の再点検の有無を組み合わせた。
16件が成功し、再送の有無、期限での交代、項目の到達と同じ宛先への重複がないことを確かめた。
変異は`wake-timeout-ignored`を含む5件を検出した。

2026年12月19日、実装候補の枯渇中に定期の処理だけが続いたときの監査間隔と、キューの前回配送時の件数の記録を変えた。
網羅モデルは実機の枠を参照せず、枯渇なしで列挙する。
配送した件数も状態遷移を変えない。
Linuxで`short`の点検回数の一致（7246回・7092回）と、変異`launch-query-uncaught`・`stop-ignored`・`command-result-dropped`・`stage-candidate-return-ignored`の検出を確かめた。
`wide`と`deep`は直前の全範囲の結果を使い、枯渇と配送の条件は`supervisor_audit_test.py`と`supervisor_notices_test.py`で直接確かめる。

2026年12月19日、週予算による停止の照合を加えた（WI 20261218-101648-001）。
網羅モデルは予算変更の提案を常に返さず、停止中の依頼の保存・再開は`supervisor_budget_test.py`で直接確かめる。
Linuxで`short`の点検回数は7246回・7092回で変わらず、`wide`と`deep`は直前の全範囲の結果を使った。
変異`launch-query-uncaught`・`stop-ignored`・`stage-candidate-return-ignored`・`command-result-dropped`を検出した。

2026年12月18日、WI 20261217-210259-001（未割当のマージ用AWIの滞留の前倒し）とWI 20261218-100423-001（engine別の交代の上限）を同じ統合候補へ合成した。
後者はモデルが列挙しない分岐に閉じる。
このため合成後にLinuxで`short`の点検回数の一致（7246回・7092回）と変異`launch-query-uncaught`・`stop-ignored`・`command-result-dropped`・`stage-candidate-return-ignored`の検出を確かめた。
`wide`と`deep`は直前の全範囲の結果を使った。

2026年12月18日、Codexのオーケストレーターの交代の上限と使用量の目安をengineで分けた（`supervisor.py`の`rotation_ceiling`と`supervisor_wakes.py`の目安に`info.engine`を渡す）。
網羅モデルは使用量の目安を超える会話を起こさず、交代理由のコンテキスト上限も列挙しない（本書の「対応と前提」と性質10の注記）ため、変更はモデルが列挙しない分岐に閉じる。
Linuxで`short`の点検回数の一致（7246回・7092回）を確かめた。
変異`launch-query-uncaught`・`stop-ignored`・`command-result-dropped`・`stage-candidate-return-ignored`の検出も確かめ、`wide`と`deep`は直前の全範囲の結果を使った。
engineごとの値は`context_policy_test.py`が直接確かめる。

2026年12月18日に、定期の仕事をスーパーバイザーのコマンドへ移した（WI 20261217-234844-003）。
モデルへコマンドの起動と結果の選択肢、性質13を加え、Linuxで全範囲の7件を実行した（5866秒）。
性質1〜13に違反はなかった。
変異`launch-query-uncaught`・`stop-ignored`・`stage-candidate-return-ignored`・`command-result-dropped`も検出された。
従量課金なし・ありの順に点検回数を示す。

- `short`: 7246回・7092回
- `wide`: 1078494回・1043733回
- `deep`: 3630417回・3517953回

2026年12月17日に交代の途中の配送を変えた後（WI 20261215-201132-001・20261216-013328-002）、Linuxで全範囲の7件を実行した（1237秒）。
変更は3つある。
交代を求めた後はturnの途中の起こしを送らない。
前任の最後のturnへ届けた伝言のIDを後任の最初の起こしへ渡す。
後任の起動が失敗か時間切れで確定したら交代を保留して前任へ配送を戻し、利用上限の交代は前任の再開で取り消す。
性質1〜12に違反はなく、変異`launch-query-uncaught`・`stop-ignored`・`stage-candidate-return-ignored`も検出された。
従量課金なし・ありの順に点検回数を示す。

- `short`: 3,738回・3,612回
- `wide`: 299,872回・288,441回
- `deep`: 960,471回・934,438回

保留と取り消しの個別の手順は`supervisor_handoff_continuity_test.py`が直接確かめる。

2026年12月16日、起動失敗継続時の自ホスト配布物更新（`recover_distribution`）と認証失敗の原因分類（`auth_stops`・`open_failure`の`context`）を加えた。
その後、Linuxで`short`（従量課金なし・あり、状態282、点検2,591回・2,567回、1.9秒）と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめた。
モデルの前提どおり配布物更新は起こさず、状態遷移と性質1〜11の判定は変わらないため、配布物更新と認証分類は`dotfiles_update_test.py`と`failure_questions_test.py`で直接確かめ、`wide`・`deep`は直前の全範囲実行の結果を使った。
2026年12月15日、利用上限に起因する停止の記録と、その休止でUWIを登録しない判定を加えた後、Linuxで全範囲を実行した（6件、1,301秒）。
性質1〜11に違反はなく、点検回数は各範囲で次の段落の値と一致した。
利用上限に起因する停止が3回続く手順は範囲に入らないため、休止の原因の判定そのものは`supervisor_limits_test.py`が確かめる。
変異`launch-query-uncaught`と`stop-ignored`も検出された。
2026年12月15日、退いた宛先への確証待ちの打ち切りと、今の宛先のturn終了時の定期の仕事の解放を加え、解放した宛先の照会が永久に未確定を返すモデルと性質9へ改訂した後、Linuxで全範囲を実行した（6件、1,107秒）。
性質1〜11に違反はなかった。
従量課金なし・ありの順に点検回数を示す。

- `short`: 2,591回・2,567回
- `wide`: 207,340回・207,028回
- `deep`: 814,703回・819,857回

その後、`supervisor.py`を行数上限に合わせて`supervisor_wakes.py`・`supervisor_handoff.py`へ純粋に分割し、`short`の点検回数の一致（2,591回・2,567回）と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめた。
2026年12月16日、利用上限に起因する停止の判定（WI 20261214-134438-001）を分割後の`supervisor.py`・`supervisor_handoff.py`へ載せ直した後に全範囲を実行した（6件、993秒）。
性質1〜11に違反はなく、点検回数は上の各範囲の値と一致し、変異`launch-query-uncaught`と`stop-ignored`も検出された。
2026年12月16日、`supervisor_handoff.py`の配布物更新による交代判定へ現世代の最小稼働時間（`DISTRIBUTION_MIN_AGE_SECONDS = 7200`、WI 20261216-011402-003）を加えた。
網羅モデルは配布物の更新を起こさない前提（本書の「対応と前提」）であり、変更はモデルが列挙しない分岐に閉じる。
このため`short`の点検回数の一致（2,591回・2,567回）と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめ、`wide`と`deep`は上の全範囲の結果を使った。
最小稼働時間の境界と他の交代理由への非影響は`supervisor_test.py`が直接確かめる。
2026年12月16日、`supervisor_inbox.py`の伝言の取り消しへ理由を、続けて守る指示へ外す条件を載せた。
網羅モデルは伝言の受付を起こさない前提（本書の「対応と前提」）のため、`short`の点検回数の一致（2,591回・2,567回）と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめ、`wide`と`deep`は上の全範囲の結果を使った。
取り消しの知らせは`supervisor_messages_test.py`が直接確かめる。
2026年12月19日、`supervisor_handoff.py`が契約の「有効なユーザーの指示」の節へ書く説明文だけを変えた（WI 20261219-151209-001.md）。
状態遷移は変わらないため、`short`の点検回数の一致（7246回・7092回）を確かめ、`wide`と`deep`は2026年12月18日の全範囲の結果（WI 20261217-234844-003）を使った。
当時の登録変異4件（3af4583の`launch-query-uncaught`・`stop-ignored`・`stage-candidate-return-ignored`・`command-result-dropped`）も検出した。
2026年12月16日、`periodic.py`の`record`へ任意の`wi`（`efficiency`でつないだWI名）の保存と`efficiency_wi`の読み取りを加えた。
`due_jobs`の期日計算・順序・再通知と網羅モデルの列挙は変わらないため、`short`の点検回数の一致（2,591回・2,567回）と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめ、`wide`と`deep`は上の全範囲の結果を使った。
保存とキュー再判定への掲載は`snapshot_shortfall_test.py`が直接確かめる。

2026年12月17日、報告済みの内容だけの終了を送出の期限（`DELIVERY_DEADLINE_SECONDS`、600秒）まで単独では起こさず、期日の近い定期の仕事を1通にまとめ、伝言へ担当の本文と報告の全文を載せる変更の後、Linuxで全範囲を実行した（6件、1,102秒）。
性質1〜11に違反はなく、点検回数は上の各範囲の値と一致し、変異`launch-query-uncaught`と`stop-ignored`も検出された。
モデルの担当の終了はレーンの報告を指さないため、単独で起こさない終了の分岐には入らない。
送出の期限、次の伝言への添付、起動し直しの後の保持、定期の仕事をまとめる条件と、全文を載せる条件は`supervisor_notices_test.py`が直接確かめる。
繰り返しの判定に使う報告のパスの読み取りが`supervisor_lines.py`にあるため、同ファイルも`verifies`に含める。
同日、繰り返しの判定を相の見出しの照合へ狭め、同じ報告の全文を1通に1回だけ載せるようにした。
モデルの担当の終了は変更の前後とも繰り返しに当たらず、状態遷移は変わらないため、`short`の点検回数の一致と変異`launch-query-uncaught`・`stop-ignored`の検出を確かめ、`wide`と`deep`は上の全範囲の結果を使った。

2026年12月17日、交代の知らせだけでは後任を起こさず、起動の依頼に引き継ぎと状態を載せ、交代の目安をオーケストレーター専用の値にし、枠が尽きる見込みの間は効率の点検を早める変更の後、Linuxで全範囲を実行した（6件、1,119秒）。
性質1〜11に違反はなく、変異`launch-query-uncaught`と`stop-ignored`も検出された。
交代の直後の起こしがなくなるため、`wide`と`deep`の点検回数は変わる。
従量課金なし・ありの順に点検回数を示す。

- `short`: 2,591回・2,567回
- `wide`: 207,411回・207,099回
- `deep`: 813,804回・818,958回

モデルは枠の見込み（`quota_pressed`）を偽に固定し、使用量の目安を超える会話も起こさない。
点検を早める条件は`supervisor_delivery_test.py`と`process_loop_status_test.py`が、交代の知らせを次の伝言に添えることと目安の値は`supervisor_test.py`と`supervisor_delivery_test.py`が直接確かめる。

同日、上の交代の変更と、性質12（候補を再点検する回の起動）を加えた変更を同じ候補へ合わせた後、Linuxで全範囲を実行した（7件、1,061秒）。
性質1〜12に違反はなく、変異`stop-ignored`と`stage-candidate-return-ignored`も検出された。
従量課金なし・ありの順に点検回数を示す（従量課金なしは2つの変更の組み合わせで増えた）。

- `short`: 2,687回・2,567回
- `wide`: 215,768回・207,099回
- `deep`: 841,651回・818,958回

2026年12月17日、急がない知らせ（正常に終わった担当、重要の印のない監査の伝言、期日の定期の仕事）を`DELIVERY_DEADLINE_SECONDS`（540秒）まで単独では起こさない変更の後、Linuxで全範囲を実行した（6件、1,208秒）。
性質1〜11に違反はなく、変異`launch-query-uncaught`と`stop-ignored`も検出された。
担当の終了は正常だけだとすべて待つ側になり、すぐに起こす順序を調べられなくなる。
そのため、モデルの出来事を担当の失敗と正常な終了の2つに分け、点検回数が増えた。
従量課金なし・ありの順に点検回数を示す。

- `short`: 3,636回・3,612回
- `wide`: 287,729回・287,729回
- `deep`: 925,697回・931,517回

知らせの種類ごとの扱いは`supervisor_batching_test.py`が直接確かめる。

同日、上の3つの変更（交代、性質12、急がない知らせのまとめ）を同じ候補へ合わせた後、Linuxで全範囲を実行した（7件、1,296秒）。
性質1〜12に違反はなく、変異`launch-query-uncaught`・`stop-ignored`・`stage-candidate-return-ignored`も検出された。
従量課金なし・ありの順に点検回数を示す（従量課金なしは変更の組み合わせで増えた）。

- `short`: 3,738回・3,612回
- `wide`: 298,791回・287,729回
- `deep`: 956,447回・931,517回

2026年12月19日、伝言の受付（`supervisor_inbox.py`の`_claim_messages`・`_ingest_message`）で、続けて守る指示を動いている全部の場所へ届ける変更をした（WI 20261219-111647-001）。
モデルのスーパーバイザーは共有の受付を持たず（`box`がNone）、この変更の前後で状態遷移は変わらない。
Linuxで全範囲を実行し（7件、5,982秒。他の検証と同時に実行）、性質に違反はなかった。
変異`launch-query-uncaught`と`stop-ignored`も検出された。
点検回数を、従量課金なし・ありの順に示す。
前の記録より増えたのは、定期の仕事のコマンドの起動と結果を既存の全ての組で試すようにした変更（commit `51c450509`）による。

- `short`: 7246回・7092回（3秒ずつ）
- `wide`: 1078494回・1043733回（690秒・603秒）
- `deep`: 3630417回・3517953回（2228秒・2454秒）

受付の順序は`git-sync-interleavings`の「tellの共有の受付」が調べる。

2026年12月15日、従量課金だけで試した会話の停止の記録と、3回続いた時に従量課金を外す切替を加えた後、Linuxで全範囲を実行した（6件、1,309秒）。
性質1〜11に違反はなかった。
従量課金なし・ありの順に点検回数を示す。

- `short`: 2,585回・2,561回
- `wide`: 204,611回・204,299回
- `deep`: 811,414回・816,568回

切替には、サブスクリプションの上限で従量課金だけの起動へ移る出来事1個と、その後の停止3個が要る。
最初の起動を含めて点検5回・出来事4個になるため、点検4回か出来事3個までのどの範囲も切替そのものには届かない。
切替の条件と切替後の起動は`supervisor_payg_test.py`が確かめる。
変異`launch-query-uncaught`と`stop-ignored`も検出された。

2026年12月15日、追送の配送結果`queued`（Antigravityの預かり）を受理の集合`DELIVERED`へ加えた後、Linuxで全範囲を実行した（6件、917秒）。
代用は`queued`を返さないため列挙は変わらず、性質1〜11に違反はなかった。
変異`launch-query-uncaught`と`stop-ignored`も検出された。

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
同日、オーケストレーターが投入したUWIへの回答を項目にする変更の後に全範囲（6件、567秒）を実行し、違反はなかった。
2026年12月12日、監査役の起動にも従量課金の指定を渡す変更（`supervisor_audit.py`、`supervisor_payg.usable`の工程の引数）の後に、性質11を加えて全範囲（6件、876秒）を実行し、性質1〜11に違反はなかった。
受付に記録の無い監査役の起動の送信のうち従量課金の指定を持つものは、従量課金ありの`short`・`wide`・`deep`で112・11,369・45,275回だった。
実行の後の差分は、コメントと試験の違反名の文言だけである。
その後、`5158e23748`から定期の仕事の案内を分ける変更を取り込んだ。
仕事のキー・順序・間隔と期日の判定は変わらず、案内の文面は性質1〜11の判定に使わない。
取り込み後の`short`と配送・監査の試験が通ったため、`wide`と`deep`は上記の結果を使った。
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

- `remote-audit-ignored`: 別の場所の監査を無視して起動する。
  `test_remote_audit_retry`が進行中・成功・失敗、この場所を含むか、起動からの経過0秒・3599秒・3600秒を組み合わせ、見送りと再照会の期限を確かめる。
- `launch-query-uncaught`: `supervisor.Supervisor._query_launch`を、起動の照会の例外を捕まえない版へ差し替える。
  期待する失敗は、通常の範囲（`short`）で本書「性質と害」の性質1・2・5・7が破れることである。
- `stop-ignored`: `supervisor.Supervisor._take_stop`を、停止要求を読まず常に偽を返す版へ差し替える。
  期待する失敗は、`short`で本書「性質と害」の性質6が破れることである。
- `stage-candidate-return-ignored`: 候補の復帰を無視し、性質12が破れる（試験は本節末尾）。
- `wake-timeout-ignored`: 今の宛先への起こしの期限を無視する。
  `test_wake_deadline`で未確定のまま900秒たっても交代せず、性質14が破れる。
- `command-result-dropped`: `supervisor.Supervisor._finish_command`を、渡すと決まった結果も渡すものなしとして扱う版へ差し替える。
  期待する失敗は、`short`で本書「性質と害」の性質13が破れることである。
- `drain-starts-audit`・`drain-remains-ignored`・`drain-never-stops`: 終了待ちの間も監査役を起動する、残る担当を無視する、残る仕事がなくても止まらない版へ差し替える。
  `test_draining_place_stops_exactly_when_the_work_is_done`の`short`で、順に性質15・16・17が破れる。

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
- `stage-candidate-return-ignored`（候補の復帰を無視する）: 性質12

候補の復帰を無視する変異は、呼出元の除外だけで待つ状態から始める2点検の試験で検出する。
`uv run --frozen python scripts/run_interleaving_mutants.py stage-candidate-return-ignored`でこの変異だけを実行できる。

## 欠陥と検証の誤りの区別

反例の各手順が実際のagents_serverで起こりうるかを確かめる。
起こらない手順があれば`World`か`events`の誤りとして直し、すべて起こりうれば`agent-basics:bugfix/SKILL.md`「バグ対応」に従う。
欠陥の見逃しを防ぐため、性質変更は設計資料か試験に意図した契約変更の根拠がある場合に限定し、根拠がなければ実装または検査枠組みを直す。
作成時には、性質8が解除を待つ上限にも当たって失敗し、仕様に合わせて性質の側を直した。

## 追従

- `periodic_notices.py`の題名・操作説明だけの変更は、`supervisor_delivery_test.py`と`supervisor_test.py`で配送と案内を確かめる。
  差分と試験から、仕事のキー・順序、期日、組み立て、配送の動作が変わらないと示せる場合だけ、網羅検査と記録の更新は不要とする。
  期日計算、状態遷移、網羅検査を移すときは移動先も`verifies`に含める。

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  未検証差分の通過を防ぐため、検証成功を確かめた後に限って`uv run --frozen pyfltr verification-sync --update .claude/skills/process-loop-supervisor-interleavings/SKILL.md`で記録を進める。
- 新しい外部の操作か待ちを足したときは、`World`の結果の選択肢か`events`へ加える。
  点検の間隔を空ける値を`State`の外に持たせたときは、枝の間で混ざらないよう`Explorer.step`で初期値へ戻す。

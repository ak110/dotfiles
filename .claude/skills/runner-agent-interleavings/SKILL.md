---
verified-digest: ef91078aeaa34fc436ff1391981ade19016609a54ea3c2d6dbf685983d2a498c
name: runner-agent-interleavings
user-invocable: false
description: >
  runnerで動く担当（IDが`a2-`で始まる）の状態と依頼を持つDB（`agent-toolkit/agent_toolkit/_common/agents_db.py`）、
  担当のプロセス（`agent-toolkit/agent_toolkit/_agents_server/runner.py`）、会話の記録の照合（`conversation_inputs.py`）、結果の受け取り（`runner_wait.py`）の書き込みの順序か照合の判定を変える時と、
  それらへ触れた変更を検査せずに統合した後に、追送・交代・中断・破棄・待機とプロセスの強制終了がどこで重なっても、
  依頼の二重の実行、依頼と結果の喪失、止めた担当の再開が起きないかを確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_common/agents_db.py
  - agent-toolkit/agent_toolkit/_agents_server/runner.py
  - agent-toolkit/agent_toolkit/_agents_server/conversation_inputs.py
  - agent-toolkit/agent_toolkit/_agents_server/runner_wait.py
  - agent-toolkit/agent_toolkit/_agents_server/runner_interleaving_test.py
---

# runnerで動く担当の、強制終了と依頼の重なりの網羅検査

担当1人について、DBの各書き込みの直前と直後でrunnerを止め、依頼か待機が届く位置と組み合わせて全部実行する。
検査は`agent-toolkit/agent_toolkit/_agents_server/runner_interleaving_test.py`で、実際の`runner`・`agents_db`・`runner_wait`とSQLiteを、模擬のエンジンで動かす。
設計は`docs/development/design-agents-server.md`「runnerで動く担当」にある。
変異の適用、反例の扱い、記録の更新、重いシナリオの打ち切りの解除は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「網羅検査の変異と記録」に従う。

## 実行

```bash
AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS=all uv run --frozen pytest -n0 -s agent-toolkit/agent_toolkit/_agents_server/runner_interleaving_test.py
```

変数がなければ、届く位置と止める位置を5か所おきに間引き、通常の試験として約20秒で終わる（依頼のない場面は間引かない）。
出力は、場面ごとの書き込みの前後の数と、実行した組の数である。
全範囲は11,034組（最初の依頼だけが24、2種の追送が各2,280、交代が2,352、中断・`stop`付きの中断・破棄が各766、待機の3つが各600）で、約650秒かかる。

## 範囲と前提

- 場面は、最初の依頼だけ、追送、実行中に渡せないエンジンへの追送、交代、中断、中断と同時の破棄（`kill`の`stop`）、破棄、待機、出力の直前に止まる待機、出力の直後に止まる待機の10個である。
  動作中の担当の交代は断られるため、交代の場面は、担当が終わってから受け付けられるまで頼み直す。
  この場面は、起動したのと同じ会話が頼む交代だけを扱う。
  結果と所有が別の会話へ移る交代と、前の所有者の待機との重なりは範囲の外である。
  終わった会話の担当の引き取り（`agents_db.take_over`）も範囲の外である。
  1回のトランザクションで、runnerが書かない所有者と起動元の列だけを替えるため、性質1〜5の書き込みとは重ならない。
  結果が新しい届け先へ1回だけ届くことは`direct_test.py`が確かめる。
  1つの実行で届くのは1件、止まるのは1回で、2件以上の追送と2回以上の強制終了の重なりは範囲の外である。
  追送、強制終了、中断の順の重なり（落ちた担当を止めた時の、先の追送の取りやめ）は、`runner_admission_test.py`が扱う。
- 不可分の1手順は、`agents_db.transaction`の1回である。
  状態を変える書き込みを、この関数を通さずに足すと検査が止めない。
- 模擬のエンジンは、渡された依頼を会話の記録へ書いてから実行する。
  実際のエンジンが記録へ書く前に止まる場合は表せない。
  この時、追送は送り直し、起動と交代は失敗を返し、交代は前の会話へ戻す（`runner_test.py`が確かめる）。
  会話の記録もClaudeの形だけである。
  ほかのエンジンの照合は`conversation_inputs_test.py`が扱い、この検査の成功は根拠にならない。
- 強制終了は、以後の書き込みとエンジンの操作をしない例外で表す。
  ディスクへの同期は検査では省くため、電源断は扱わない。
- 前のrunnerが残したCLIは止まったものとする（`runner.stop_leftovers`は差し替える）。
  残りを確かめ直す順序は`runner_test.py`が扱う。
- 引き受ける者のない起動の取り下げ（`agents_db.withdraw`）と、runnerの引き受け（`begin_run`）の重なりは、範囲の外である。
  `withdraw`は`run_id`が空で`state`が`starting`であることを、`begin_run`は破棄済みでなく仕事が残ることを、それぞれ1回のトランザクションで確かめる。
  `begin_run`は前の`run_id`を確かめないため、二重の引き受けは担当のOSロックが防ぐ。
- 候補の枠切れなどで失敗した交代と、続けて失敗した担当・落ちている間に中断した担当の交代と追送は、`runner_client_test.py`が扱う。
- 常駐（`steward.py`）の起動、資格情報を渡すための直接の起動、起動・操作する側（`runner_client.py`）は、`runner_client_test.py`・`runner_client_delivery_test.py`・`steward_test.py`が扱う。
- 起動枠を待つ間と、会話を開き直す間に届く中断は、`runner_admission_test.py`が扱う（この検査は枠の上限を使わない）。
- 終わりを待たない中断（`timeout`が0）の後の強制終了は、`runner_client_test.py`が扱う。

## 性質と害

| 性質 | 破れた時の害 |
| --- | --- |
| 性質1: 同じ依頼を2回実行しない | コマンドや書き込みが2回行われる |
| 性質2: どの依頼にも返答があり、受け付けたと返した依頼は実行されている | 送った側が待ち続けるか、行われていない作業を済んだと扱う |
| 性質3: 実行した依頼の結果は、会話とturnごとに1つだけ届く（止める依頼がある実行と、起動か交代が失敗を返した実行を除く） | 成果が届かないか、同じ結果へ2回処置する |
| 性質4: runnerを起動し直せば必ず仕事がなくなり、破棄した担当は残らない | 担当が止まったまま残るか、止めたはずの担当が動き出す |
| 性質5: runnerが例外で終わらない | 担当が失敗として終わる |
| 性質6: 待機は結果を失わず、2回出すのは出力の直後に止まった時だけとする。終わった担当は待機の対象に残らない | 結果が届かないか、`atk agents wait`が終わらない |

## 検査が働く証拠

変異は、変数`AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT`へ名前を指定して当てる。

- `resend-taken`: 会話の記録を見ずに、送った後の追送を送り直す。
  期待する失敗は性質1である。
- `drop-late-send`: 終わった担当に残る依頼を、仕事と数えない。
  期待する失敗は性質4である。
- `leave-open-on-close`: 破棄の時に、残りの依頼へ断りを返さない。
  期待する失敗は性質2である。
- `drop-previous-result`: 次のturnを始める前に、終わったturnの結果を残さない。
  期待する失敗は性質3である。
- `forget-conversation`: 交代で替わった会話の一覧を残さない。
  期待する失敗は性質3である。
- `consume-before-print`: 待機が、出力の前に受け取りの印を付ける。
  期待する失敗は性質6である。

## 追従

対象を変えたら、上の全範囲を実行する。
反例は、「届く位置」と「止める位置」をコードの書き込みの順に置き換えて読む。
書き込みを足した時は`agents_db.transaction`を通し、依頼の種類を足した時は場面を加える。

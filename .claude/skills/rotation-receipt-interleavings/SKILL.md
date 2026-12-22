---
verified-digest: 412bf86588fd0293e4f3169d665f9add8ab43e961207d455c8deeccbcd160de5
name: rotation-receipt-interleavings
user-invocable: false
description: >
  agents_serverの担当の引き取り、`session_registry.py`の後任の予約と確定、`service_context.py`の照会範囲の引継ぎ、
  waitの取り出し・案内の記録・応答配送を変える時と、
  これらのコードに触れた変更を検査せずに統合した後に、委譲1件と移譲2回までの順序を確かめる時に使う。
verifies:
  - agent-toolkit/agent_toolkit/_agents_server/delegation_ownership.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff.py
  - agent-toolkit/agent_toolkit/_common/session_registry.py
  - agent-toolkit/agent_toolkit/_agents_server/service_context.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_control.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_local.py
  - agent-toolkit/agent_toolkit/_agents_server/service_start_requests.py
  - agent-toolkit/agent_toolkit/_agents_server/agents_wait.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_journal.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_journal_test.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_origins.py
  - agent-toolkit/agent_toolkit/_agents_server/retained_results.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_summary.py
  - agent-toolkit/agent_toolkit/_agents_server/delegation_ownership_test.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff_lineage_test.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff_successor_test.py
  - agent-toolkit/agent_toolkit/_agents_server/rotation_receipt_model_test.py
  - agent-toolkit/agent_toolkit/_agents_server/agents_wait_journal_test.py
---

# 引き取り・後任予約・待機結果の案内の有界検査

委譲1件と移譲2回までの設計モデルを全列挙する。
正当な所有者を拒否すると後任が起動せず、同じ前任に後任が複数できると処置が重なる。
案内の保証は「失わない（at-least-once）」で、案内の前に結果を失うと処置できない。
同じ結果の重複は処置を重ねるため、出力の後・記録の前に止まった待機がある順序に限って許し、到達した重複を数えて出力する。

## 実行

dotfilesの対象worktreeで実行する。

```bash
uv run --frozen pytest -n 0 -s agent-toolkit/agent_toolkit/_agents_server/rotation_receipt_model_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/service_handoff_{lineage,successor}_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/{agents_wait_journal,wait_journal}_test.py
```

モデルの出力には到達状態数、重複した案内の状態数、各負の対照の最短反例を含む。
旧判定による正当な所有者の拒否、受理済み予約の置換を、それぞれ対応する性質違反として検出する。
宛先ごとに記録を持つ旧設計（`per-recipient-journal`）と、記録のロックで移譲と確定を直列化しない変更（`unlocked`）は、停止のない重複（`once-unless-crashed`）として検出する。
所有を確かめ直さずに前任が出力する変更、出力の前に記録する変更、記録の前に原本を消す変更は、所有者へ案内せず読めもしない結果（`lost`）として検出する。

2026年12月11日、0件の判定の診断へ判定に使った件数を渡す変更（`wait_origins.Memo.counts`）の後に上の3コマンドを実行し、到達状態7788で負の対照を含め成功した。
同日、この変更へdevelopの`0228c0f7d9`を取り込んだ後にも上の3コマンドを実行し、到達状態7788で性質の違反はなく、実操作の試験36件も成功した。
この2回は、2つの書込主体の待機と0件の診断の変更が回収のモデルに触れないことの回帰の確認であり、変更そのものはモデルの外である（「実装との対応」）。
変更そのものは`_agents_server/wait_origins_test.py`と`_agents_server/process_loop_writer_test.py`が直接確かめる。
2026年12月14日、旧名の結果を補う列挙を一覧が変わった時だけにする変更（`retained_results.LegacyScan`と`expose_legacy_slots`の戻り値）の後に上の3コマンドと変異2件を実行し、到達状態7788で性質の違反はなく、実操作の試験37件と変異の検出も成功した。
旧名の補いはモデルの外で、`_agents_server/load_sampling_test.py`が直接確かめる。
2026年12月15日、追送の前に引き継ぎ記録を読む所有者を、物理の親・その会話の委譲元・移譲先の所有者へ広げる変更（`ServiceSessionControl._check_handoff_send`）の後に、上の3コマンドと変異2件を実行した。
変更はhandoff後任への追送の受理と、引き継ぎ済みの前任への追送の拒否の両方に適用される。
到達状態は7788で性質の違反はなく、実操作の試験39件も成功した。
変異`per-recipient-journal`は`scripts/run_interleaving_mutants.py`が検出した。
変異`no-owner-check`は共有の実行枠を待つ間に同スクリプトの1変異あたり600秒の上限を超えた。
そこで`rotation_receipt_model_test.py::test_ownership_and_announcement_model`を単独で実行し、性質`lost`の失敗を確かめた。
この実行には変数`AGENT_TOOLKIT_ROTATION_RECEIPT_INTERLEAVINGS_MUTANT=no-owner-check`を付けた。
後任側と前任側の追送の照合はモデルの外で、`_agents_server/service_handoff_lineage_test.py`が直接確かめる。
同日、この変更（WI 20261214-194727-001）をマージ用AWIの組として、従量課金の仮計上の変更（WI 20261215-111003-001）とdevelopの変更へ合わせた後にも上の3コマンドを実行し、到達状態7788で性質の違反はなく、実操作の試験39件も成功した。
2026年12月15日、終了時刻の無い結果の公開を見送る判定（`retained_results.skip_missing_end`と`publish_result`の`ValueError`）を加えた。
その後に上の3コマンドと変異2件を実行し、到達状態7788で性質の違反はなく、実操作の試験37件と変異の検出も成功した。
この判定は公開の前段でモデルの外にあり、`_agents_server/status_file_failures_test.py`と`_agents_server/service_projection_test.py`が直接確かめる。
同日、上の2つの変更（WI 20261214-194727-001・20261214-194727-002）と従量課金の仮計上の変更（WI 20261215-111003-001）を合わせた後にも上の3コマンドを実行し、到達状態7788で性質の違反はなく、実操作の試験39件も成功した。
2026年12月15日、待機記録の行の`quota_failure`へ認証の失敗の判定も載せる変更の後に上の3コマンドと変異2件を実行し、到達状態7788で性質の違反はなく、実操作の試験37件と変異の検出も成功した。
行に載せる判定の中身はモデルの外で、`_agents_server/quota_failure_test.py`と`_agents_server/process_loop_quota_test.py`が直接確かめる。
2026年12月16日、この変更（WI 20261214-134438-001）を上の12月15日の各変更を含むdevelopへ合わせた後にも上の3コマンドと変異2件を実行し、到達状態7788で性質の違反はなく、実操作の試験39件と変異の検出も成功した。
2026年12月17日、`handoff_from`失敗時の`pending`予約解放（WI 20261215-114755-001）と`start_status`の引き継ぎ確認の所有者範囲の共用（WI 20261215-120400-001）の後に上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、実操作の試験41件と変異2件の検出も成功した。
後任予約の失敗時解放と`start_status`の所有者確認はモデルの外で、`_agents_server/service_handoff_successor_test.py`と`_agents_server/service_handoff_lineage_test.py`が直接確かめる。
2026年12月18日、登録簿の起動情報の統合で出力の観測を引き継ぐ変更（WI 20261217-234844-004）の後に上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、実操作の試験41件と変異2件の検出も成功した。

2026年12月19日、通常の非同期起動に失敗したときの案内を加え、上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、後任の試験17件、待機の試験24件と変異の検出も成功した。
通常の起動の成否はモデルの外で、`manager_start_test.py`で先行候補と各試行の未作成の証拠を組み合わせて確かめた。

2026年12月19日、旧世代の登録の解放条件を変更した。
Linuxでモデルと実操作の試験50件が成功し、`per-recipient-journal`と`no-owner-check`を検出した。

2026年12月19日、起動前の拒否で出す診断を固定項目に絞る変更の後に再検証した。
到達状態は7,788で、有界モデルと引き継ぎ・待機の試験50件が成功し、別に実行した変異`per-recipient-journal`と`no-owner-check`を検出した。
起動判定と所有の順序を保ち、診断の内容は`agent-toolkit/agent_toolkit/_agents_server/service_start_dispatch_test.py::test_sync_caller_scope_logs_only_fixed_metadata`で検証した。

2026年12月21日、0件の判定の診断で状態ファイルの不在と解釈の失敗を分けて示す変更（WI 20261221-103611-001）の後に、上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、実操作の試験41件と変異2件の検出も成功した。
待機の判定と終了コードは変わらず、表示の違いはモデルの外で`_agents_server/wait_origins_test.py`が直接確かめる。
同日、自動再開が引き取った結果の印へ引き取った主体を書く変更（WI 20261218-161811-001）の後にも、上の3コマンドと変異2件を実行し、同じ結果だった。
印は案内と回収の順序を変えず、主体の区別はモデルの外で`_agents_server/manager_recovery_test.py`が直接確かめる。

2026年12月21日、引き継ぎの所有の照合で、スーパーバイザーと歴代のオーケストレーターを同じ所有者とみなす変更（`StartRequests.same_owner`）の後に、モデルと変異2件、引き継ぎと待機の実操作の試験を実行した。
モデルの9件と、実操作を含む関連の試験206件が成功し、変異`per-recipient-journal`と`no-owner-check`を検出した。
モデルの所有者は会話1つで表すため、この同一視はモデルの外である。
MCPとCLIの全ての組、サービスの再起動、オーケストレーターの交代、担当からの拒否は`_agents_server/service_handoff_lineage_test.py`が直接確かめる。

同日、接続の種別を登録簿へ残す変更（`session_registry.publish`の`confirmed_connection`）の後にも、モデル、引き継ぎと待機の実操作の試験、変異2件を実行し、67件の成功と変異の検出を確かめた。
保存する項目を1つ足すだけで、所有と予約の順序は変わらない。

2026年12月21日、引き継ぎ済みの前任への追送の拒否文と、`start_status`の`started`の応答の表示項目を変えた後に再検証した。
到達状態7788で性質の違反はなく、モデルの試験9件、実操作の試験42件と変異2件の検出も成功した。
後任の予約と所有の順序は変わらず、文面と応答はモデルの外で、`_agents_server/service_handoff_lineage_test.py`と`_agents_server/service_start_requests_test.py`が直接確かめる。

2026年12月21日、管理サービス層が配送前に断った`send_message`の拒否へ配送区分を付ける変更（WI 20261221-111922-001）の後に、上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、モデルの試験9件、実操作の試験42件と変異2件の検出も成功した。
拒否の文面と判定の順序は変えず、区分の付与はモデルの外で、`_agents_server/service_send_delivery_class_test.py`と`_agents_server/service_handoff_lineage_test.py`が直接確かめる。
2026年12月21日、`agents_wait.py`の待機記録の行を説明するdocstringと、`retained_results.py`の警告の文面（WI 20261221-122638-001）だけを変えた後に再検証した（WI 20261221-122835-001）。
上の変更と合わせた後、Linuxで到達状態は7,788、有界モデルと引き継ぎ・待機の試験51件が成功し、変異`per-recipient-journal`と`no-owner-check`を検出した。

同日、上の3つの変更（所有の照合の同一視、接続の種別の記録、追送の拒否文と`start_status`の表示）を同じ系統へ合わせた後に、モデルの試験9件、引き継ぎ・待機・起動要求の実操作の試験81件、変異2件の検出が成功した。
さらに`develop`の上の変更（WI 20261221-103611-001・20261218-161811-001・20261221-122835-001）と合わせた後にも、モデルと実操作の試験、変異2件の検出が成功した。

同日、lane-20261218-153034-003（配送区分）へ`develop`（a74d45f825）を取り込んだ後に、上の3コマンドを再実行した。
到達状態7788で性質の違反はなく、試験68件が成功した。

2026年12月22日、旧世代の片付け（`service_prune`）が結果の原本を読めるかを調べる`retained_results.turn_result_state`を加えた後に、上の3コマンドを実行した（WI 20261221-180604-001）。
到達状態7788で性質の違反はなく、モデルの試験9件、引き継ぎの試験35件、待機の試験24件が成功した。
追加は読み取りだけの判定で案内と回収の順序を変えず、モデルの外で`_agents_server/service_prune_test.py`が直接確かめる。
検査の実行枠が混んでいたため、変異2件は実行していない。
同日、同じ判定が終了識別の欠けた原本と印と識別の違う終了別の原本を読取不能とするよう直した後にも上の3コマンドを実行し、到達状態7788で性質の違反はなく、モデルの試験9件、引き継ぎの試験35件、待機の試験24件が成功した（変異は実行していない）。

2026年12月22日、登録簿の状態の判定を`SessionResolution.phase`の区分へまとめた（WI 20261222-114526-002）。
受け入れる状態と操作の順序は変えていない。
Linuxで上の3コマンドの68件が成功し、変異`per-recipient-journal`・`no-owner-check`を検出した。
`wait_origins.py`・`service_context.py`・`agents_wait.py`の判定の一部はモデルの外で、`session_registry_phase_test.py`と`turn_phase_test.py`の表が直接確かめる。
表にない箇所（`service_handoff.py`など）は、置き換え前後の条件の読み比べで確かめた。

同日、process-loopの交代で退いた全世代の未回収の担当をスーパーバイザーへ移し、所有の照合を`StartRequests.same_owner`にそろえた（WI 20261222-111926-001）。
Linuxで上の3コマンドの70件が成功し、到達状態7788で性質の違反はなく、変異2件を検出した。
複数の世代からの引き取りはモデルの外で、`_agents_server/service_handoff_lineage_test.py`と`delegation_ownership_test.py`が直接確かめる。

2026年12月22日、`service_context.py`の監視で、自動再開の待ちの前進を0.1秒ごとから1秒ごとの巡回へまとめる変更（WI 20261209-163007-001）の後に、上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、モデルの試験9件、引き継ぎと待機の試験59件と変異2件の検出も成功した。
待ちを確かめる間隔はモデルの外で、`_agents_server/service_context_test.py`が直接確かめる。

同日、上の3つの変更を1つの系統へ合わせた後に、Linuxで上の3コマンドの70件が成功し、到達状態7788で性質の違反はなく、変異2件を検出した。

2026年12月22日、書き手が落ちて残った状態ファイルの担当を待機の対象から外す判定と、引き継ぎの起動の失敗を新規の起動と同じ判定で記録する変更（WI 20261222-104400-001）の後に、上の3コマンドと変異2件を実行した。
到達状態7788で性質の違反はなく、試験68件と変異の検出も成功した。
外すのは、結果も通知も残らず、登録簿が終了を示す担当だけで、案内と回収の順序は変わらない。
どちらもモデルの外で、`_agents_server/delegation_flow_e2e_test.py`と`_agents_server/service_handoff_test.py`が直接確かめる。

同日、`service_context.py`の`poll_handoff_children`が対象のない時に返す応答へ、引き取りの案内を加えた後に、上の3コマンドと変異2件を実行し、到達状態7788と試験68件、変異の検出が成功した（WI 20261222-114312-001）。
応答の文面だけで、回収と案内の順序は変わらない。
案内は`_agents_server/delegation_ownership_test.py`と`_agents_server/service_handoff_collection_test.py`が直接確かめる。

同日、上の変更を全て合わせた後に、Linuxで上の3コマンドの70件が成功し、到達状態7788で性質の違反はなく、変異2件を検出した。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

このモデルは実装の関数を差し替えない。
変数`AGENT_TOOLKIT_ROTATION_RECEIPT_INTERLEAVINGS_MUTANT`で選んだ欠陥の名前を主検査`test_ownership_and_announcement_model`の`_explore`へ渡し、モデルをその欠陥の分岐で探索させる。
期待する失敗は、`_contract`が判定する本書「性質と害」の性質の名前で示す。

- `per-recipient-journal`: 記録を宛先ごとに持つ旧設計の版にする（`_journal`・`_seen`の分岐）。
  期待する失敗は性質`once-unless-crashed`である。
- `no-owner-check`: 所有を確かめ直さずに前任が出力する版にする（`_step`の分岐）。
  期待する失敗は性質`lost`である。

`_KNOWN_REGRESSIONS`の7つの欠陥は、通常の試験でも`test_model_rejects_known_regression`が負の対照として確かめる。
対象のコードかモデルを変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py per-recipient-journal no-owner-check`で上の変異が今も検出されることを確かめる。
欠陥の名前を改名・削除すると、未定義の名前として収集の時点で失敗するため、同スクリプトの`MUTANTS`と本節を合わせて直す。
性質を足したときは、それを破る欠陥をモデルと`_KNOWN_REGRESSIONS`へ加え、同スクリプトにも登録する。

## 性質と害

`rotation_receipt_model_test.py`の`_contract`が、到達した全状態の全遷移で判定する。

| 性質 | 覆う害 |
| --- | --- |
| `owner`: 予約は現在の所有者か正当な後続系列にだけ許し、それ以外は拒否する | 正当な所有者が拒否されて後任が起動しないか、所有していない担当が後任を作る |
| `one-successor`: 同じ前任への予約は1つに限り、受理済みの予約を置き換えない | 同じ前任に後任が複数でき、処置が重なる |
| `lost`: 公開した結果が、どの所有者へも一度も案内されず（案内の回数は全所有者の合計で数える）、進行中の読み取りもなく、現在の所有者が読める未記録の原本も待ち行列にない状態に至らない | 結果がどの担当にも案内されないまま消え、処置できない |
| `once-unless-crashed`: 全所有者への案内と所有を失った待機の出力の合計が2回以上になるのは、それまでに出力の後・記録の前に止まった待機があった順序に限る | 同じ結果に処置を重ねる |

`lost`の保証は全宛先を通じた1回以上（at-least-once）で、移譲の後に後任へ配り直すことは求めない。
そのため、先任へ案内してから原本を消した後に移譲した状態は、後任への案内も原本もないが違反としない。
進行中の読み取りがある間は、その待機が出力か停止まで進めば判定の対象に戻るため、判定から除く。

照会が状態を変えないことと、終了した子を実行中と答えないことは、モデルの照会の定義から必ず真になり、実装の誤りを検出できないため性質に数えない。
照会の前後で所有が変わらないことは`delegation_ownership_test.py`の実操作試験が確かめ、終了状態の報告はセッションの状態を扱う通常の試験（`manager_registry_test.py`など）が扱う。

## 実装との対応

- 移譲、照会、予約: `ServiceHandoff._handoff_sessions`の照会は所有の読み取りだけを行う。
  移譲は`delegation_ownership.transfer_lock`内で確定する。
  `ServiceLocalSessionControl._call_local`では、予約時に`operation_lock`の下で現在の所有を確認し、同じ前任に1つの予約を確保する。
  物理起動元と、現在の所有か正当な後続系列を分ける。
- 結果の読み取り、案内、記録: `agents_wait`は未案内の項目を`retained_results.peek_result`・`notice_inbox.read_notices`で待ち行列に置いたまま読む。
  本文ファイルを書いてから`wait_journal.locked`で待ち行列のrootの記録をロックし、`wait_origins.may_collect`で所有を確かめ直して出力し、`wait_journal.Writer.flush`で鍵を追記する。
  ロックの外で`retire_result`・`consume_notices`で原本を消す。
  案内行の待機対象数は、`_Route.running_sessions` が所有者を照合した担当の状態から `_activity_summary` が集計する。
  所有の確認・記録・原本の削除の順序は変わらない。
  移譲で引き取った子の未案内の項目は移譲前の経路に残り、後任はその経路と同じrootの記録を読む。
  `delegation_ownership.move`は同じ記録のロックの下で所有表を書き換える。
  記録に鍵（終了回、通知、API再試行）がある原本は、案内せずに消すだけにする。
  Claudeの解除待ちの通知は原本を消費せず、案内済みの鍵だけを追記する。
  モデルは鍵を記録する順序を扱い、通知する保留の種類は扱わない。
  状態の投影・鍵の生成・保留の案内を変えた時は、`_agents_server/agents_wait_activity_test.py`の利用上限通知の試験で初回・重複抑止・別の保留と通知対象外を確かめる。
- モデルの1手順では移譲確定、予約確定、照会、読み取り、出力、記録、原本の削除、待機の停止を別々に進める。
  モデルの`readings`は並行する待機（所有者ごとに1つ）の所有者と確定の段の進みで、移譲の前に読んだ前任の待機と後任の待機が並ぶ順序を含む。
  出力と記録の間は記録のロックを持つ区間で、移譲と他の待機の確定はその間待つ。
- モデル中の正当な後続系列は所属が確認済みであることを前提にする。
  実際の系列の確認と旧所有者の拒否は実操作試験で扱う。
- モデルの成功は宣言した状態の内側の結果であり、実装の全順序・複数の担当・任意回数の移譲や必ず将来に回収できることは保証しない。
  実装との対応は後段の実操作試験で別に確かめる。
- 待機は書込主体ごとの経路で数え、同じ宛先を2つの書込主体（`root.json`と`<会話ID>.json`）で待つ構成はモデルの外である。
  process-loopのスーパーバイザーは両方で待つ。
  他の書込主体に残る結果の回収・0件の判定値・重複の防止は`_agents_server/wait_origins_test.py`で確かめる。
  実際の待機から点検への取り込みと、材料が変わらない時の起動の抑止は`_agents_server/process_loop_writer_test.py`で確かめる。

2026年12月16日、基点11f9543fのLinuxの隔離環境で、追従対象の追加に合わせて「実行」のモデルと実装の回帰試験を再実行し、合計48件が成功した。
モデルと合成した記録の試験で、実サービスでの所有移譲を確認したものではない。

2026年12月22日、実行中の担当への追送を、同じ所有者（スーパーバイザーと歴代のオーケストレーター）の別の会話が持つ時は、その会話のmanagerへ渡す変更をした（WI 20261222-130556-001）。
同じ日の起動の失敗の記録の変更と合わせた状態で、上の3コマンドと変異2件を実行した。
性質の違反はなく、関連する実操作の試験と合わせた100件が成功し、変異`per-recipient-journal`と`no-owner-check`を検出した。
所有の記録と予約の順序は変えない。
届ける先の選択はモデルの外で、`_agents_server/service_running_owner_send_test.py`が直接確かめる。

2026年12月22日、引き継ぎの起動が後任を作る前に失敗した時、通常の起動と同じ未作成の印（`service_start_requests.settle_failure`）で失敗と成否不明を分ける変更をした（WI 20261222-123849-001）。
失敗の理由も記録へ残す。
上の追送の変更と合わせた同じ実行で確かめた。
未作成と確かめた記録だけが再試行を受け付け、予約の取り合いの順序は変えない。
失敗の区分はモデルの外で、`_agents_server/service_handoff_failure_test.py`が直接確かめる。
同日、`develop`の同じ目的の変更（WI 20261222-104400-001）と合わせ、判定を`settle_failure`へ一本化した後に、上の3コマンドを再実行し、モデルの試験9件と実操作の試験59件が成功した。
同日、旧世代に残る同じ所有者の会話へも追送を届ける変更（`service_session_local.py`・`service_start_requests.py`）の後にも、上の3コマンドを再実行し、同じ件数が成功した。
同日、`develop`（e862429de4）と合わせ、実行中の判定を`SessionState.phase`の区分にそろえた後に、上の3コマンドの70件と変異2件を実行し、違反はなく、変異を検出した。

## 追従

検証対象の操作で共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`verifies`へ加える。

対象を変更したときは、`agent-basics:formal-verification`の追従の手順に従う。
正常な予約と拒否、2回の所有移譲、照会の前後、取消と応答消失からの再取得に実際に到達したことを確かめ、負の対照が構文エラーでなく元の性質違反で失敗することを確かめる。
検証と対応関係を確認した後に、`uv run --frozen pyfltr verification-sync --update .claude/skills/rotation-receipt-interleavings/SKILL.md`で記録を更新する。

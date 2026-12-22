---
verified-digest: 4c599824fa033e2e7fae01e94c85677c7c3465207be65704bea37305f14ced3c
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

到達状態は7788である。

次はモデルの外で、括弧内の試験が直接確かめる。

- 登録簿とturnの区分による終了の判定（`session_registry_phase_test.py`、`turn_phase_test.py`）。
  `service_handoff.py`の、中間の子の稼働の判定と、破棄済みの子を除く判定は試験で確かめていない。
- 複数の世代からの引き取り（`_agents_server/service_handoff_lineage_test.py`、`_agents_server/delegation_ownership_test.py`）。
- 対象のない時の引き取りの案内（`_agents_server/delegation_ownership_test.py`、`_agents_server/service_handoff_collection_test.py`）。
- 実行中の担当への追送を、同じ所有者の別の会話が持つ時の届け先（`_agents_server/service_running_owner_send_test.py`）。
- 引き継ぎの起動が後任を作る前に失敗した時の、失敗と成否不明の区分（`_agents_server/service_handoff_failure_test.py`）。
- 自動再開の待ちを確かめる間隔（`_agents_server/service_context_test.py`）。
- 書き手が落ちて残った担当を待機の対象から外す判定と、引き継ぎの起動の失敗の記録（`_agents_server/delegation_flow_e2e_test.py`、`_agents_server/service_handoff_test.py`）。
- runnerで動く担当（IDが`a2-`で始まる）の結果の受け取りと、登録簿の解決（`_agents_server/runner_interleaving_test.py`、`_agents_server/runner_client_test.py`）。
  状態ファイルと案内の記録を使わない。
  `handoff_from`ではIDを変えずに、結果と所有を交代を頼んだ側へ移すため、このモデルの引き取りと後任の予約を通らない。
  交代の順序は`runner-agent-interleavings`の「交代」の場面が確かめる。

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
- 次はモデルの外で、括弧内の試験が直接確かめる。
  - 旧名の結果を補う列挙（`retained_results.LegacyScan`、`load_sampling_test.py`）。
  - 後任側と前任側の追送の照合、引き継ぎ済みの前任への追送の拒否文と`start_status`の応答（`service_handoff_lineage_test.py`、`service_start_requests_test.py`）。
  - 後任予約の失敗時の解放と`start_status`の所有者確認（`service_handoff_successor_test.py`、`service_handoff_lineage_test.py`）。
  - スーパーバイザーと歴代のオーケストレーターを同じ所有者とみなす照合。
    モデルの所有者は会話1つで表す（`service_handoff_lineage_test.py`）。
  - 配送前の拒否へ付ける配送区分（`service_send_delivery_class_test.py`、`service_handoff_lineage_test.py`）。
  - 終了時刻の無い結果の公開の見送り（`status_file_failures_test.py`、`service_projection_test.py`）と、読取不能の判定`retained_results.turn_result_state`（`service_prune_test.py`）。
  - 待機記録の行の`quota_failure`の中身（`quota_failure_test.py`、`process_loop_quota_test.py`）。
  - 通常の起動の成否（`manager_start_test.py`）と、起動前の拒否で出す診断（`service_start_dispatch_test.py`）。
  - 待機の診断の表示（`wait_origins_test.py`）と、自動再開が結果を引き取った主体の区別（`manager_recovery_test.py`）。

モデルと合成した記録の試験は、実サービスでの所有移譲を確認しない。

## 追従

検証対象の操作で共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`verifies`へ加える。

対象を変更したときは、`agent-basics:formal-verification`の追従の手順に従う。
正常な予約と拒否、2回の所有移譲、照会の前後、取消と応答消失からの再取得に実際に到達したことを確かめ、負の対照が構文エラーでなく元の性質違反で失敗することを確かめる。
検証と対応関係を確認した後に、`uv run --frozen pyfltr verification-sync --update .claude/skills/rotation-receipt-interleavings/SKILL.md`で記録を更新する。

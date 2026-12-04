---
verified-digest: b22bc0508734918051e9cf8745f8c45946ece0fa8c9cc6de3b1e7cf450b55b8b
name: rotation-receipt-interleavings
user-invocable: false
description: >
  agents_serverの担当の引き取り、後任の予約、照会の所有境界、waitの取消・結果回収・応答配送を変える時と、
  これらのコードに触れた変更を検査せずに統合した後に、委譲1件と移譲2回までの順序を確かめる時に使う。
verifies:
  - agent-toolkit/agent_toolkit/_agents_server/delegation_ownership.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_control.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_local.py
  - agent-toolkit/agent_toolkit/_agents_server/service_start_requests.py
  - agent-toolkit/agent_toolkit/_agents_server/agents_wait.py
  - agent-toolkit/agent_toolkit/_agents_server/handoff_wait.py
  - agent-toolkit/agent_toolkit/_agents_server/handoff_wait_results.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_delivery.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_receipt.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_run.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_summary.py
  - agent-toolkit/agent_toolkit/_agents_server/delegation_ownership_test.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff_lineage_test.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff_successor_test.py
  - agent-toolkit/agent_toolkit/_agents_server/rotation_receipt_model_test.py
---

# 引き取り・後任予約・待機結果の受領の有界検査

委譲1件と移譲2回までの設計モデルを全列挙する。
正当な所有者を拒否すると後任が起動せず、同じ前任に後任が複数できると処置が重なる。
受領前に結果を失うと処置できず、同じ結果を二重に渡して受領すると処置が重なる。

## 実行

dotfilesの対象worktreeで実行する。

```bash
uv run --frozen pytest -n 0 -s agent-toolkit/agent_toolkit/_agents_server/rotation_receipt_model_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/service_handoff_{lineage,successor}_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/delegation_ownership_test.py -k 'public_transfer_delivers_only_unreceived or late_notice'
```

モデルの出力には到達状態数と各負の対照の最短反例を含む。
旧判定による正当な所有者の拒否、受理済み予約の置換、取消後の二重回収、別経路からの二重送達、確定後の応答消失による回復不能を、それぞれ対応する性質違反として検出する。

## 実装との対応

- 移譲、照会、予約: `ServiceHandoff._handoff_sessions`の照会は所有の読み取りだけを行う。
  移譲は`delegation_ownership.transfer_lock`内で確定する。
  `ServiceLocalSessionControl._call_local`では、予約時に`operation_lock`の下で現在の所有を確認し、同じ前任に1つの予約を確保する。
  物理起動元と、現在の所有か正当な後続系列を分ける。
- 結果の公開、受領、送達: `agents_wait`と`handoff_wait.take_transfer`を通り、回収した候補は`handoff_wait_results.collect`で退避してから元の入口を退役させる。
  `wait_delivery`の保存・表示と`wait_receipt`の受領の確認を同じ操作とは扱わない。
  終了状態だけの応答を結果本文の受領としない。
  受領を確認済みの終了回は、同じ回の後続通知でも受領済みとして扱う。
  別の終了回へ受領を引き継がない。
- モデルの1手順では移譲確定、予約確定、照会、結果の永続化、回収確定、応答送達を別々に進める。
  取消は回収確定より前、応答消失は回収確定の後に一度だけ入れる。
  再取得は結果を読めることと回収の確定回数を別々に確かめる。
  通常の回収と回復の経路を区別し、両経路を合わせた送達回数も確かめる。
- モデル中の正当な後続系列は所属が確認済みであることを前提にする。
  実際の系列の確認と旧所有者の拒否は実操作試験で扱う。
- モデルの成功は宣言した状態の内側の結果であり、実装の全順序・複数の担当・任意回数の移譲や必ず将来に回収できることは保証しない。
  実装との対応は後段の実操作試験で別に確かめる。

## 追従

対象を変更した時は、`agent-basics:formal-verification`の追従の手順に従う。
正常な予約と拒否、2回の所有移譲、照会の前後、取消と応答消失からの再取得に実際に到達したことを確かめ、負の対照が構文エラーでなく元の性質違反で失敗することを確かめる。
検証と対応関係を確認した後に、`uv run --frozen pyfltr verification-sync --update .claude/skills/rotation-receipt-interleavings/SKILL.md`で記録を更新する。

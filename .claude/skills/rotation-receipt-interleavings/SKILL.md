---
verified-digest: 9ea7fe88a97ef168ab7a60c65bdcc6e4c803a33cfb5a891f06065aa150717cd6
name: rotation-receipt-interleavings
user-invocable: false
description: >
  agents_serverの担当の引き取り、後任の予約、照会の所有境界、waitの取り出し・案内の記録・応答配送を変える時と、
  これらのコードに触れた変更を検査せずに統合した後に、委譲1件と移譲2回までの順序を確かめる時に使う。
verifies:
  - agent-toolkit/agent_toolkit/_agents_server/delegation_ownership.py
  - agent-toolkit/agent_toolkit/_agents_server/service_handoff.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_control.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_local.py
  - agent-toolkit/agent_toolkit/_agents_server/service_start_requests.py
  - agent-toolkit/agent_toolkit/_agents_server/agents_wait.py
  - agent-toolkit/agent_toolkit/_agents_server/wait_journal.py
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
案内の前に結果を失うと処置できず、同じ結果を二度案内すると処置が重なる。

## 実行

dotfilesの対象worktreeで実行する。

```bash
uv run --frozen pytest -n 0 -s agent-toolkit/agent_toolkit/_agents_server/rotation_receipt_model_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/service_handoff_{lineage,successor}_test.py
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_agents_server/agents_wait_journal_test.py
```

モデルの出力には到達状態数と各負の対照の最短反例を含む。
旧判定による正当な所有者の拒否、受理済み予約の置換、案内済みの項目の再案内（`once`）、記録の欠落による出力消失後の回復不能（`recoverable`）を、それぞれ対応する性質違反として検出する。
記録の前に原本を消す変更と、原本を所有者別の退避先へ移してから記録する旧設計（退避の後に移譲して待機が止まる順序）は、現在の所有者が読めず記録も無い項目（`stranded`）として検出する。

## 実装との対応

- 移譲、照会、予約: `ServiceHandoff._handoff_sessions`の照会は所有の読み取りだけを行う。
  移譲は`delegation_ownership.transfer_lock`内で確定する。
  `ServiceLocalSessionControl._call_local`では、予約時に`operation_lock`の下で現在の所有を確認し、同じ前任に1つの予約を確保する。
  物理起動元と、現在の所有か正当な後続系列を分ける。
- 結果の読み取り、案内、記録: `agents_wait`は未案内の項目を`retained_results.peek_result`・`notice_inbox.read_notices`で待ち行列に置いたまま読む。
  本文ファイルを書いてから`wait_journal.append`で宛先ごとの記録へ追記し、出力の後に`retire_result`・`consume_notices`で原本を消す。
  移譲で引き取った子の未案内の項目は移譲前の経路に残り、後任はその経路を読む。
  自分の記録か移譲前の経路の記録に鍵（終了回、通知、API再試行）がある原本は、案内せずに消すだけにする。
- モデルの1手順では移譲確定、予約確定、照会、読み取り、記録と出力、原本の削除、待機の停止、出力の消失、記録からの再取得を別々に進める。
  モデルの`reading`は読み取った待機の所有者で、移譲の後も前任の待機が記録まで進む順序を含む。
- モデル中の正当な後続系列は所属が確認済みであることを前提にする。
  実際の系列の確認と旧所有者の拒否は実操作試験で扱う。
- モデルの成功は宣言した状態の内側の結果であり、実装の全順序・複数の担当・任意回数の移譲や必ず将来に回収できることは保証しない。
  実装との対応は後段の実操作試験で別に確かめる。

## 追従

対象を変更した時は、`agent-basics:formal-verification`の追従の手順に従う。
正常な予約と拒否、2回の所有移譲、照会の前後、取消と応答消失からの再取得に実際に到達したことを確かめ、負の対照が構文エラーでなく元の性質違反で失敗することを確かめる。
検証と対応関係を確認した後に、`uv run --frozen pyfltr verification-sync --update .claude/skills/rotation-receipt-interleavings/SKILL.md`で記録を更新する。

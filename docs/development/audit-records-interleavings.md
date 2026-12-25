# 総当たり試験の追従履歴

形式検証スキル（`.claude/skills/*-interleavings/SKILL.md`）の追従で、全シナリオを再実行するかの判断に使う所要と範囲の記録を収録する。

## .claude/skills/git-sync-interleavings/SKILL.md：追従：2026年12月1日〜14日

- 所要: Linux（Git 2.47.3）で全6シナリオ（1,639通り。403・17・395・199・38・587通り）を1つのプロセスで実行すると、2026年12月7日に負荷平均約35の共有ホストで4,150秒、同日の別の実行（`405ab357c2`）で2,024秒だった。
  2026年12月8日の負荷平均約20のホストでは、`separate-clones` 370秒、`shared-clone` 12秒、`conflict` 774秒、`conflict-shared-clone` 407秒、`worker-external` 18秒、`worker-conflict` 588秒だった。
- 既知の反例: `separate-clones`の98通りは、2026年12月8日にpushの拒否行の複数の空白への対応と上流の前進の取り込みの回数制限の撤去（WI 20261208-051836-004）で解消し、`_KNOWN_FINDINGS`と`xfail`を外した。
- 再実行を省いた判断: この総当たり試験の主体は`Storage.mutation`と`Mutation.commit`を直接呼び、`wi/mutations/transitions.py`も`background_sync.finish_local_save`も通らない。
  2026年12月の追従では、これらだけを変えてcommitの単位・`push_pending`・Gitの操作と順序を変えない変更は、`shared-clone`（17通り）か補助試験と関連試験の成功を確かめて記録を進めた。
- 確かめていない範囲: 適用前に状態を確かめた側が上流の着手し直しで拒否されて変更を残さないことは`wi/lease_test.py`の実Gitの2クローンの試験、一括指定での確認は一括操作のCLI試験で確かめる。
  レーンへの返却の記録と回収の競合そのものを並行させた試験はない。
  別に確かめたのは、返却を記録した後の再利用と回収の並行（`lane-allocation-interleavings`の`returned-reuse-vs-delete`）と、操作ごとに返却を終えてから回収する逐次の実行（`lane_cleanup_test.py`）だけである。

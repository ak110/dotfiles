# 運用上の不変条件を観測する箇所

| 関心 | 実装・検査の所在 |
| --- | --- |
| 配布rootの照合と複製 | `service_distribution`、`agents_server`の配布物複製 |
| 遮断条件 | 統合hook `pretooluse` の一覧、`agent-toolkit/agent_toolkit/_hooks/block_hooks_invariant_test.py` |
| 通常パスの読込予算 | `agent-toolkit/agent_toolkit/hook_budget_test.py` |
| 所有終了・更新後の回収 | `managed_temp/sweep.py`、`update`のprune |
| 出力上限の監視 | `output_budget`、`agent-toolkit/agent_toolkit/_hooks/output_budget_test.py` |

# 依存関係の更新

`make update` の主な対象は `uv.lock`、 `agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、 Git管理下の全ての `Cargo.lock`（`rust/atk-launcher` と `rust/claude-statusline`）である。
手元の全量のpytest（約26,000件）は1,500秒の上限で打ち切られうる（2026年11月30日に約60%で打ち切り）。

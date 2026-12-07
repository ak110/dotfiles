# 依存関係の更新

`make update` の主な対象は `uv.lock`、 `agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、 `rust/claude-statusline/Cargo.lock` である。
2026年11月30日の依存更新では、手元の全量のpytest（約26,000件、4 worker）が1,500秒の上限で約60%まで進んで打ち切られた。

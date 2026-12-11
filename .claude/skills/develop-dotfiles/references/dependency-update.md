# 依存関係の更新

`make update` の主な対象は `uv.lock`、 `agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、 Git管理下のすべての `Cargo.lock` である。
手元の全量のpytest（約26,000件）は1,500秒の上限で打ち切られうる（2026年11月30日に約60%で打ち切り）。
公開から日の浅い版を採用しない方針は`docs/development/development.md`「サプライチェーン攻撃対策」にある。
実際の期間（`exclude-newer`）とパッケージごとの除外（`exclude-newer-package`）は2か所にあり、それぞれ別の解決にだけ適用される。
プロジェクトの解決には`pyproject.toml`の`[tool.uv]`、ランチャーの解決には`agent-toolkit/scripts/launch.py`冒頭のスクリプトメタデータの`[tool.uv]`を使う。
公開直後の自作パッケージの版へ上げるときは、両方の除外にそのパッケージがあるかを確かめる。

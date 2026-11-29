# 依存関係の更新

## 自動チェックと依存更新

GitHub Actionsのハッシュピンだけを更新する場合は`make update-actions`を使う。
それ以外では、現行の`Makefile`で`update`とその子targetを読み、依頼された依存が実際の処理対象に入る場合だけ`make update`を候補にする。

`make update`の主な対象は`uv.lock`、`agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、`rust/claude-statusline/Cargo.lock`である。
前二者の更新後は`ci-deps-check`でコンテナー内の依存導入を検証し、`prek autoupdate`、`mise lock`、`pinact`の更新へ進む。
Rustの依存は`Cargo.toml`の制約内で更新し、fmt・clippy・testを実行する。

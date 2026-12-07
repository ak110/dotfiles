# 依存関係の更新

依存を更新する担当が、依頼された対象だけを既存の更新手段で更新し、検証した差分として渡せるようにする。

## 自動チェックと依存更新

GitHub Actionsのハッシュピンだけを更新する場合は`make update-actions`を使う。
それ以外では、現行の`Makefile`で`update`とその子targetを読み、依頼された依存が実際の処理対象に入る場合だけ`make update`を候補にする。

`make update`の主な対象は`uv.lock`、`agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、`rust/claude-statusline/Cargo.lock`である。
前二者の更新後は`ci-deps-check`でコンテナー内の依存導入を検証し、`prek autoupdate`、`mise lock`、`pinact`の更新へ進む。
Rustの依存は`Cargo.toml`の制約内で更新し、fmt・clippy・testを実行する。

## 更新後の全体検証

依存更新後の全体の検証は、既定ではCI全体が持つ。
手元で全量を実行するかは`agent-basics:check-execution/references/verification-scope.md`「ローカルとCIの分担」の比較で決める。
既定にした理由は手元の所要であり、2026年11月30日の依存更新では、手元の全量のpytest（約26,000件、4 worker）が1,500秒の上限で約60%まで進んで打ち切られた。
統合前に全体の結果を得たい時は、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」の手順4の`scripts/ci_candidate.py`を使う。

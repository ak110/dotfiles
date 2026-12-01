# 依存関係の更新

依存を更新する担当が、依頼された対象だけを既存の更新手段で更新し、検証した差分として渡せるようにする。

## 自動チェックと依存更新

GitHub Actionsのハッシュピンだけを更新する場合は`make update-actions`を使う。
それ以外では、現行の`Makefile`で`update`とその子targetを読み、依頼された依存が実際の処理対象に入る場合だけ`make update`を候補にする。

`make update`の主な対象は`uv.lock`、`agent-toolkit/scripts/launch.py.lock`（`uv lock --upgrade --script`）、`rust/claude-statusline/Cargo.lock`である。
前二者の更新後は`ci-deps-check`でコンテナー内の依存導入を検証し、`prek autoupdate`、`mise lock`、`pinact`の更新へ進む。
Rustの依存は`Cargo.toml`の制約内で更新し、fmt・clippy・testを実行する。

## 更新後のローカル全体検証

更新後にローカルで全体を検証する場合（`agent-basics:check-execution/references/verification-scope.md`「ローカルとCIの分担」で全件を選んだ場合）は、`make sync`の後にpytestとそれ以外を分けて実行する。
pytest以外は`uv run --frozen pyfltr run --no-fix --disable=pytest`で実行する。
pytestは`.claude/skills/develop-dotfiles/references/verification.md`「ローカル全量のpytestの分割実行」で実行する。
2026年11月30日の依存更新では、全量のpytest（約26,000件、4 worker）が1,500秒の上限で約60%まで進んで打ち切られ、完了分の結果も再利用できなかったためである。

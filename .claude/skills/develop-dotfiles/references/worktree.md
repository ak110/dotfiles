# worktreeでの環境とランチャーの仕様

| 対象 | 挙動・設定 |
| --- | --- |
| 恒久環境の初期化 | `mise run bootstrap`、`mise bootstrap`、`make setup`、`uv tool install --editable`、`prek install`、`git config --local commit.template`は回収後も残る設定や導入を行う |
| linked worktreeの信頼 | 元のcheckoutの`mise.toml`を共有する。例は`MISE_STATE_DIR='<専用状態領域の絶対パス>' mise trust '<主checkoutの絶対パス>/mise.toml'`で、検証にも同じ`MISE_STATE_DIR`を渡す。agent-toolkitの保存先も分けるときは`AGENT_TOOLKIT_STORAGE_ROOT`ですべてを付け替える（`XDG_STATE_HOME`だけの差し替えは`atk`が拒否する） |
| `make sync` | リポジトリ直下の仮想環境に同期し、リンクされた既定環境や別worktreeの環境を拒否する |
| Makeの検証 | `make format`、`make test`、`make test-browser`、`make test-agents-live`は子の`uv run`に`UV_NO_SYNC=true`を渡す |
| PATH上の`bin/atk`と`uv run atk` | 同じリポジトリのworktreeがcwdならその`agent-toolkit/scripts/atk`へ委ね、Git管理外や別リポジトリは複製元で実行する（配布物の`scripts/atk`は配布された実体の固定rootを使う） |
| `agents_server`の保存先 | `AGENT_TOOLKIT_STORAGE_ROOT`にmanaged-tempの専用ディレクトリを設定すると通常の世代登録簿と分離される |

環境準備の観測は`docs/development/audit-records-project-environment.md`「develop-dotfiles：回収予定の作業場所の環境準備：2026年10月1日」にある。

公開CIを再現する例（Bash、試行用worktreeのルート）:

```bash
(
  export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
  make sync && uv run --frozen pytest pytools/_internal/verify_worktree_venv_test.py
)
```

`make sync`は同期前に`check-worktree-venv`で環境の所属を検査する。
Make内の指定は呼び出し元に残らず、後続の`uv run --frozen`でも同期が起こり得るため、例では検査とその子まで試行側の絶対パスを渡している。

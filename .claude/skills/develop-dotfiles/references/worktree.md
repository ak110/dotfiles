# worktreeでの環境とランチャーの仕様

守る結果: ユーザーの恒久環境や既設フックを汚染せず、検証対象worktree固有の依存とランチャーで正確に動作確認する。

## 作業ツリーの準備

1. 恒久環境と回収する検証用の環境を分ける。
   回収し忘れるのを防ぐため試行用worktreeは`atk trial-worktree create`で作って`id`を控え、登録簿に残らない`git worktree add`の直接の実行やコピーでは代用しない。
   回収予定の領域はローカル依存の同期だけにとどめ、CLI導入、ブートストラップ、Gitフック・テンプレート変更は恒久環境に限る（下の設定表を参照）。
   一時複製でWindowsの更新を最後まで試す場合は、本書「Windowsの更新を最後まで試す」を使う。
2. 複製元と異なる`mise.toml`や専用状態領域を使う場合は、作成者が検証前に設定の絶対パスを`mise trust`へ渡す（linked worktreeは元チェックアウトのルートの設定、複製なら複製先）。
   専用状態領域の利用・信頼登録が許可されなければmiseが要る検証を未検証とし、許可されるときは検証にも同じ環境変数を渡す。
   設定の`trusted_config_paths`を置き換えてしまう`MISE_TRUSTED_CONFIG_PATHS`は使わず`MISE_STATE_DIR`を使う。
   managed-tempに作った信頼済みリポジトリの複製で担当を起動するだけなら、`atk agents start`がその担当にだけ信頼を渡すため、この準備は要らない。
3. 信頼登録後にルートの`make sync`で専用の`.venv`を`uv.lock`と`.python-version`に合わせ、二重管理を防ぐため`agent-toolkit/`には別仮想環境を作らない。
   PyPIの名前解決に失敗し、許可されたローカルキャッシュ（`pyproject.toml`の`[tool.uv] sources`のGitHubのタグの依存を含む）が使えるときだけ`UV_OFFLINE=1 make sync`を試し、後続のuvにも同じ値を渡す。
   同期できなければ依存する検証を未検証とする。
   Makeの外からuvを起動するときも、この専用環境を使うことを確かめる。
   公開CIの失敗を試行用worktreeで再現するときは、試行のルートで同期前に `export UV_PROJECT_ENVIRONMENT="$PWD/.venv"` とし、`make sync` が成功したら同じシェルでテストやチェックを実行する。
   この一連の操作はサブシェルに閉じ、子コマンドでも同期先を変えない（例は後掲）。
4. 変更した`atk`を動かす担当とその委譲先・入れ子の操作へ、対象worktreeの`agent-toolkit/scripts/atk`の絶対パスを渡し、`info`のルートが対象worktreeと一致するかを確かめる。
   `agents_server`を直接動かすときは親子とも通常の世代登録簿と分ける（下の設定表を参照）。
5. プロセス終了後に`atk trial-worktree finish <ID> --expected-path <作成先>`で回収し、変更・合成コミットを捨てるときだけ`--discard`を使う。

## 設定と起動例

| 対象 | 挙動・設定 |
| --- | --- |
| 恒久環境の初期化 | `mise run bootstrap`、`mise bootstrap`、`make setup`、`uv tool install --editable`、`prek install`、`git config --local commit.template`は回収後も残る設定や導入を行う |
| linked worktreeの信頼 | 元のチェックアウトの`mise.toml`を共有する。例は`MISE_STATE_DIR='<専用状態領域の絶対パス>' mise trust '<主チェックアウトの絶対パス>/mise.toml'`で、検証にも同じ`MISE_STATE_DIR`を渡す。agent-toolkitの保存先も分けるときは`AGENT_TOOLKIT_STORAGE_ROOT`ですべてを付け替える（`XDG_STATE_HOME`だけの差し替えは`atk`が拒否する） |
| `make sync` | リポジトリ直下の仮想環境に同期し、リンクされた既定環境や別worktreeの環境を拒否する |
| Makeの検証 | `make format`、`make test`、`make test-browser`は子の`uv run`に`UV_NO_SYNC=true`を渡す |
| PATH上の`bin/atk`と`uv run atk` | 同じリポジトリのworktreeがcwdならその`agent-toolkit/scripts/atk`へ委ね、Git管理外や別リポジトリは複製元で実行する（配布物の`scripts/atk`は配布された実体の固定ルートを使う） |
| `agents_server`の保存先 | `AGENT_TOOLKIT_STORAGE_ROOT`にmanaged-tempの専用ディレクトリを設定すると通常の世代登録簿と分離される |

環境準備の観測は`docs/development/audit-records-project-environment.md`「develop-dotfiles：回収予定の作業場所の環境準備：2026年10月1日」にある。

公開CIを再現する例（Bash、試行用worktreeのルート）:

```bash
(
  export UV_PROJECT_ENVIRONMENT="$PWD/.venv"
  make sync && uv run --frozen pytest pytools/_internal/verify_worktree_venv_test.py
)
```

`make sync`は同期前に`check-worktree-venv`で環境の所属を確かめる。
Make内の指定は呼び出し元に残らず、後続の`uv run --frozen`でも同期が起こり得るため、例ではテストの実行とその子プロセスまで試行側の絶対パスを渡している。

## Windowsの更新を最後まで試す

修正を含む一時複製で`update-dotfiles`を最後まで試す場合は、修正のコミットを認可済みの候補ブランチへ反映する。
そのコミットのCI `update-dotfiles-upgrade (windows)`（使い捨てのGitHub-hosted Windowsランナー）が省略されず成功したことを確かめる。
特定の起動条件が要るときは同種の使い捨てランナーで成立を確かめてから起動し、確かめられなければ見送り、後始末に普段の環境への再適用を使わない。
ユーザー単位の共有状態破壊とOS差の見逃しを防ぐため、普段のWindows上での全工程直接起動やLinux Docker結果での証拠代用は行わず使い捨てWindowsランナーで確かめる。

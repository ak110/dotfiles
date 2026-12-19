# 開発環境・CIのプロジェクト別仕様

各リポジトリの実際の設定と手順の所在: `AGENTS.md`、`docs/development/development.md`、`.github/workflows/**`。

## 専用worktreeの準備

起動元も準備を任されたレーン担当も、共有Git設定（`core.hooksPath`、`commit.template`など）と既設フックを変えずに検査を始める。
準備済みなら初期化を繰り返さない。
pytilpack・pyfltr・smprでは開発用フックを導入する`make setup`を避け、`make sync`の成功と同期したPython環境での検査開始を確かめる。
glatasksは同リポジトリの`AGENTS.md`のworktree手順、gv・lcは次節の専用worktreeの手順を使う。

## gv / lc（Windows用プロジェクト）の特殊事情

- `~/gv`: Debian/Ubuntuで`mise install`の後に`mise run setup-linux`を実行すると、cargo-xwinによるWindowsターゲットのクロスビルド環境がGit管理外の`.mise.local.toml`へ設定される。
  以後はWindowsと同じ手順で`mise run test`・`mise run build`とpre-commitのpyfltr hookを使える。
  Linuxの`mise run test`はclippy・cargo-deny・テストのコンパイルまでにとどめ、テストの実行はWindows CIで確かめる。
  LinuxビルドはRAR展開を除外する（`--cfg gv_no_rar`）。
- `~/lc`: `mise run setup-linux`で環境を構築すると、`mise run test`（`dotnet-test`を除く全チェック）と、配布用exeを出力する`mise run build`を実行できる。
  `dotnet-test`はWindows CIで確かめる。
- 両リポジトリとも、Linuxからは`LOCALAPPDATA`を与えずにmiseを起動できる。
  `~/gv`の`mise.toml`はこの値を参照せず、`~/lc`の`mise.toml`はWindows用タスクの内側でだけ参照するためである。
- 専用worktree（process-wiのレーンなど）では、既存の開発用Gitフックを変えずに検査を始められるよう、依存の導入と実在の確認だけにとどめる。
  レーンからは`mise run setup-linux`と`prek install`を呼ばず、初回の検査を始められることと既存のフックが変わっていないことを、準備の完了とは別に確かめる。
  両リポジトリとも専用worktreeで`mise trust`し、`mise exec -- pnpm install --frozen-lockfile`で追跡済みのlockfileから依存を入れる。
  - lc: OS側の.NET実行用ライブラリを前提とし、`mise install`をpnpmの導入より先に行う。
    `mise exec -- dotnet --list-sdks`と`mise exec -- pnpm exec markdownlint-cli2 --version`の成功で、対象SDKとworktreeのNode依存を使えることを確かめる。
  - gv: ホストにclang・lld・llvm、対象のRustツールチェーンとWindows用ターゲット、cargo-xwinがあることを確かめる。
    同じホストで検証済みの`.mise.local.toml`のクロスビルド設定をworktreeへ渡し、絶対パスのcargo runnerをworktree自身の`scripts/cargo_runner_linux.sh`へ付け替えてから`mise trust`する。
    設定が指す共有のツール・SDKのディレクトリとpnpmの依存が実在することを確かめ、前提がなければ不足項目を返し、`sudo apt-get`などのホスト側の導入を起動しない。
cargo-denyの導入例は `taiki-e/install-action@v2` と `with: tool: cargo-deny`。
ツール名をタグにする `taiki-e/install-action@cargo-deny` はSHA固定後に更新で参照できなくなる場合がある。

## フックのコマンド対応

| リポジトリ | フックの起動コマンド |
| --- | --- |
| dotfiles | `uv run --project . --frozen python scripts/pyfltr_precommit.py --hook` |
| pyfltr | 自身を `uv run` で起動 |
| その他 | `uvx --exclude-newer-package pyfltr2=false --from pyfltr2 pyfltr fast` |

dotfilesではprekから対象パスを受け取り、`fast` サブコマンドではなく `run --commands=fast` を使う。
miseのprek導入例: `mise exec -- prek install -c .pre-commit-config.yaml`。
Markdownの軽量検査は `markdownlint-fast` と `textlint-fast` が受け持つ。

## 依存差分チェックの対象

dotfilesで直接比較される定義は `uv.lock`、 `rust/claude-statusline/Cargo.lock`、workflowのaction、miseロック配下の `package.json`。
`agent-toolkit/scripts/launch.py.lock` は直接対象外で、 `agent_toolkit_dependencies_invariant_test.py::test_locked_versions_match_root_lock` とルートの監査によって間接的に覆う。
`mise.lock` と `.chezmoi-source/dot_config/mise/mise.lock` のツール版はPRチェック・既存定期監査とも対象外。
定期監査の `audit.yaml` では、後から判明した `uv.lock` とGit管理下のすべての `Cargo.lock`（`rust/atk-launcher` と `rust/claude-statusline`）の脆弱性も対象となる。

| リポジトリ | 対象または除外理由 |
| --- | --- |
| pyfltr | Python依存を検知する。 |
| glatasks | `pnpm-lock.yaml` のnpm依存を検知する。 |
| gv | Cargoとnpmの依存を検知する。 |
| lc | npm依存を検知する。中央管理の `Directory.Packages.props` は一部しか認識されないため、NuGetは既存の定期監査に任せる。 |
| pytilpack | 除外。ライブラリのlockfileは開発専用で、意図的に依存の警告を無効にしている。 |
| smpr | 除外。非公開リポジトリの Dependency Reviewに必要な GitHub Advanced Security を個人アカウントでは使えない。 |

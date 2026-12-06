# dotfilesの作業ツリーの準備

専用worktreeや検証用複製を準備する担当は、既存の作業環境を保ち、対象の依存と実行条件がそろった環境を後続の担当へ渡す。

## 作業ツリーの準備

1. 恒久的な作業ツリーと、検証後に回収する複製を分ける。
   - 回収予定の検証用複製は、managed-tempの一時ルート直下に`mktemp -d '<一時ルート>/<用途>-XXXXXXXX'`で領域を作り、その中へ`atk trial-worktree create`で作る。
     引数は`<領域>/<名前> --repo <複製元> --base <完全OID>`とし、返された`id`を回収まで控える。
     裸の`git worktree add`で作ると、中断や担当の終了の後に所有と処分条件が分からず残る。
     通常のファイルコピーで複製すると、内部の`.claude/worktrees/`や`.venv`まで実容量で複製してしまう。
   - 一時複製でWindowsの更新を最後まで試す場合は、`.claude/skills/develop-dotfiles/references/verification-publishing.md`「Windowsの更新を最後まで試す」を使う。
   - 回収予定の領域ではローカルの依存の同期だけを行い、Git hookとテンプレートは既存の設定を使う。
     共有CLIの導入元と共通のGit設定は、領域の回収後も残す必要がある。
     そのため`mise run bootstrap`、`mise bootstrap`、`make setup`、`uv tool install --editable`、`prek install`、`git config --local commit.template`は恒久的に使う作業ツリーの初期設定に限る。
     観測と再検証の手順は`docs/development/audit-records-project-environment.md`「develop-dotfiles：回収予定の作業場所の環境準備：2026年10月1日」に記載がある。
2. 複製元と異なる絶対パスで`mise.toml`を参照する領域と、miseの状態ディレクトリ（`MISE_STATE_DIR`）を切り替える領域では、作成者が検証の前に`mise trust`を実行する。
   信頼する設定ファイルは絶対パスで指定し、信頼登録は状態ディレクトリ配下へ保存される。
   - linked worktreeは複製元の信頼設定を共有するため複製元のルートの`mise.toml`への1回の実行で十分である。
     `.claude/worktrees/`配下で主checkoutの`mise.toml`が未信頼と出る時、worktree側の`mise.toml`だけを信頼しても直らない。
     許可された専用状態領域を検証に使う場合は、`MISE_STATE_DIR='<専用状態領域の絶対パス>' mise trust '<主checkoutの絶対パス>/mise.toml'`を実行し、検証にも同じ`MISE_STATE_DIR`を渡す。
     agent-toolkitの保存先も分ける時は`AGENT_TOOLKIT_STORAGE_ROOT`で全てを付け替える（`XDG_STATE_HOME`だけの差し替えは`atk`が拒否する）。
     状態領域の指定や信頼登録が許可されない時は、miseを要する検証を未実施として報告する。
   - 検証用の複製では複製先の`mise.toml`の絶対パスを指定し、状態ディレクトリを差し替えた環境では自動チェックの時と同じ環境変数を渡す。
   - `MISE_TRUSTED_CONFIG_PATHS`は既存の信頼登録を上書きして複製元を未信頼へ戻すため、指定を避ける。
3. 信頼設定の後でルートの `make sync` を実行し、専用の `.venv` を `uv.lock` と `.python-version` へ合わせて後続へ渡す。
   - 同期するのはリポジトリ直下のPython仮想環境だけで、`agent-toolkit/` には仮想環境を作らない。
     mise管理のツールやshimは別に準備する。
   - `make sync`は環境の実体を確かめ、リンクされた既定の環境や別の作業ツリーに属する環境を拒否する。
   - PyPIの名前解決で失敗した場合は、専用環境へ同期する権限と利用を許可されたローカルキャッシュがあれば `UV_OFFLINE=1 make sync` を実行する。
     `uv.lock` と `.python-version` に必要な依存とPythonがそろえば同期でき、同期後の `uv run` にも `UV_OFFLINE=1` を渡す。
     キャッシュが足りないか同期を許可されない時は、同期を要する検証を未実施として報告する。
   - `make format`、`make test`、`make test-browser`、`make test-agents-live`は同期後の検証と子の `uv run` に `UV_NO_SYNC=true` を渡す。
     Makeを経由しないuvや明示の `uv sync` を起動する時も専用環境を確認する。
4. 専用worktreeの変更を`atk`で動かす場合（`atk serve`を含む）は、起動するファイルごとに選ばれる実体を確かめる。
   - PATH上の`atk`が複製元の`bin/atk`を指す時、cwdが同じリポジトリのworktree配下ならそのworktreeの`agent-toolkit/scripts/atk`へ処理を委ね、Git管理外や別リポジトリでは複製元の実装を実行する（`uv run atk`も同じ判定）。
   - 配布物の`scripts/atk`は、その配布物の固定のルートで起動する。
   - 検証や調査を委譲する時は、委譲先と入れ子で呼ぶコマンドへ`<対象worktreeの絶対パス>/agent-toolkit/scripts/atk`を渡す。
   - 使うCLIの`info`サブコマンドで、動作するルートが検証の対象と一致することを確かめる。
   - worktreeのコードから`agents_server`を直接起動する確認では、起動元とその子に専用の保存先を渡す。
     `AGENT_TOOLKIT_STORAGE_ROOT`を`managed-temp`内の専用ディレクトリの絶対パスに設定する。
     通常の委譲の世代登録簿を使わない。
5. 作業を終え、起動したプロセスが終了したら、`atk trial-worktree finish <id> --expected-path <作成先>`で複製を回収する。
   空になった領域は`rm -r --`で回収する（原則7、`agent-basics:quality-principles/references/ownership.md`）。
   無視対象の生成物（`.venv`など）は一緒に捨てる。
   検証のために加えた変更や合成コミットを捨てる時だけ`--discard`を付け、保持された時は返された理由を解消して再実行する。

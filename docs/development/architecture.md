# アーキテクチャ

リポジトリの構成はソースから読み、本書には構成から読めない対象環境の決定と、構成を変える時の確認だけを置く。

- [ホスト別配布とOpenCode](architecture-distribution.md)

## 対象環境とスクリプトの配置

配布対象と開発対象でサポート範囲が異なるため、ファイル追加時にどちら用かを確認する。

- エンドユーザー: LinuxとWindows（配布対象。`install.sh`・`install.ps1`・`install-claude.sh`・`install-claude.ps1`とchezmoi管理ファイルはすべて両OS対応とする）
- 開発者: Linuxのみ（`make test`・prek・CIの開発系ジョブはLinux前提。macOS・Windowsでのローカル開発は非対応で構わない）

agent-toolkitを使うのは、dotfilesを入れた私用と仕事のLinux・Windowsと、Claude Codeのクラウド（`install-claude-cloud.sh`）である。
agent-toolkitだけを入れるローカルの環境はない。
このほか、claude.aiとCowork、公開マーケットプレイスから使う人がいる（[導入の形態](architecture-distribution.md#導入の形態)）。

配置先（`scripts/`・`libexec/`・`bin/`）の選び方は`pytools-edit`の「配置規約」に従う。
`scripts/`はLinux前提で書いてよいが、CIのWindows jobで動くもの（`scripts/check_update_dotfiles_upgrade.py`）はWindowsでも動く書き方とする。

### Gitの対応バージョンの下限

agent-toolkitのGit呼び出しは、Git 2.47以上に対応する。
例外として、`install.sh`と`update-dotfiles`は、OSのGit（Ubuntu 22.04の2.34.1）でも最後まで動く書き方に保つ。
新しい環境はaptのGitで導入を始め、`update-dotfiles`が知らせるPPAのコマンドをユーザーが実行するまで、そのGitを使うためである。
CIはコンテナーに入っているGitだけで試験し、下限のGitでの試験は置かない。

### `bin/`を変えるときの確認

`bin/`直下のスクリプトを追加・移設・削除する際は、以下を同時に見直す。

- Linuxの配布設定: `.bashrc`のPATH追加行
- Windowsの配布設定: `pytools/_internal/setup_bin_path.py`によるユーザーPATH追記
- `.github/workflows/ci.yaml`から呼ぶ`scripts/ci_verify_linux.sh`・`scripts/ci_verify_windows.ps1`

新しいOS別`run_*`スクリプトを追加する場合は`.chezmoiignore`にも除外エントリを追加する。

### ホーム配下のファイルを編集する前の確認

`~/.config/`・`~/.claude/`などホーム直下のファイルを編集する場合、まず`chezmoi managed | grep <相対パス>`で配布対象かを確認する。
配布対象であれば`.chezmoi-source/`側を編集する（直接編集は次回`chezmoi apply`で上書きされる）。
テンプレートからリポジトリルートのファイルを参照する場合は`{{ .chezmoi.workingTree }}`を使う（例: `{{ include (joinPath .chezmoi.workingTree "pyproject.toml") }}`）。
設定の出所調査には`git config --show-origin --get <key>`も有効。

## bash補完（`completions/`）

対象はLinuxのbashのみで、Windowsではbash補完を提供しない。
補完スクリプトはログイン時の`register-python-argcomplete`実行コストを避けるため事前生成してリポジトリにチェックインする。
手書き補完が必要な場合（`bin/`配下のコマンドのうち`gen_completions.py`の収集対象外のものなど）は`completions/<name>.bash`を新規追加する。
`_`プレフィックスのファイルは自動生成物の慣習として予約する。

## 元データとコピーの区別

次の組は別の事実であり、片方の値で他方を判定しない。
表示用の索引、控え、派生値は元データとして扱わない。

- 論理所有と実際の起動元: 担当・レーン・WIの論理所有はスーパーバイザーの会話ID、担当の実際の起動元は担当のDBの`launcher`（更新の前から動いている管理サービスの担当では、登録簿の`launcher_session_id`）にある。
- 結果の保存と表示: 終了結果・待機が案内した鍵・上り通知は、担当のDBと待機の記録（更新の前から動いている管理サービスの担当では、状態ファイル）で判定し、hook・statusline・画面はそこから作る表示である。
  オーケストレーターの画面表示で届いたと判断せず、スーパーバイザーの記録と配送の結果で確かめる。
- 現在の割当と凍結した統合対象: レーンの所有登録の`wis`は現在の割当、保存済み計画の`related_wis`とレーンの`integration`記録は凍結した統合対象である。
  凍結した計画の後に同じレーンへ足したAWIは、新しい一覧に載せる。
- 配布済みのバージョンと稼働中のバージョン: 導入した配布物のバージョンと、稼働プロセスが起動時に確定したバージョンは別に観測し、導入の成功だけで稼働中のバージョンの一致を判断しない（[公開単位ごとの反映と稼働中のバージョンの確認](operations-services.md#公開単位ごとの反映と稼働中のバージョンの確認)）。

## Python依存環境の共有

agent-toolkitの共有依存環境は、Pythonの実行ファイル、OS・アーキテクチャ、依存の固定内容（`scripts/launch.py.lock`）だけで識別し、配布root、プラグインのバージョン、文書・コード・lint設定の差では分けない。
別の配布rootやworktreeでも準備済みの環境を共有し、コードと資源は起動ごとのrootを`PYTHONPATH`の先頭に置いて参照する。
この境界でplugin専用のuv環境指定を解除し、pyfltrがチェック対象のリポジトリの依存環境を使えるようにする。
更新後の新規起動は新しい依存キーへ切り替え、稼働中の更新前のプロセスが使う環境は回収しない。
準備のコマンドは`.claude/skills/agent-toolkit-edit/references/implementation.md`「起動と依存の準備」にある。

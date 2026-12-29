---
name: pytools-edit
user-invocable: false
description: >
  `pytools/`、`scripts/`、`libexec/`、`bin/`、`rust/`配下のコマンドラインツール、スクリプト、フックスクリプトを
  新規作成・編集するときに使う。
  LinuxとWindowsのペアファイル（`.sh`と`.cmd`・`.ps1`、`bin/<name>`と`bin/<name>.cmd`、`.sh.tmpl`と`-windows.ps1.tmpl`、
  `*.posix.json`と`*.win32.json`など。置き場所を問わない）を編集するときにも使う。
  配置規約、実装規約、PEP 723、cmdファイルのエンコーディングを扱う。テストの配置は`develop-dotfiles`が扱う。
---

# pytools・scripts・binの編集

守る結果: エンドユーザーの環境と対象OS（Linux・Windows）で同じように起動・動作する配置と実装でCLI・スクリプトを届ける。
コマンドラインツールやスクリプトを改める担当は、誰がどの環境で起動するかから配置と公開範囲を決める。
実装時は呼び出し元、対象OS、配布した後の終了状態を、本書の対応する規約で確かめる。
テストの配置と検証の手順は`.claude/skills/develop-dotfiles/SKILL.md`の表から選ぶ。

## 配置規約

- `pytools/`のトップレベルには、`project.scripts`から参照する公開CLIモジュール（`<name>.py`かサブパッケージ`<name>/`）を置き、bash補完（argcomplete）に対応させる。
  サブパッケージにする場合は、`__init__.py`で`_cli.py`の`main`を再エクスポートし、`project.scripts`からはパッケージの`main`を参照する。
- 内部だけで使うヘルパーは`pytools/_internal/`に置く。
- 開発とCIの工程（prek、Makefile、pyfltr、CI）から起動するスクリプトは`scripts/`に置く。
- 他のプログラムから呼ばれ、`pytools`の外でエンドユーザーの環境（LinuxとWindows）で動く実行ファイル（`bin/`のランチャー、chezmoiの後処理、systemdユニット、フック定義から起動するスクリプトなど）は`libexec/`に置き、両OSで動くように書く。
- ユーザーがPATHから直接起動するコマンドは`bin/`に置く。
  置き場所に迷ったら、エンドユーザーの環境で実行されるかで`scripts/`か`bin/`・`libexec/`かを決め、他のプログラムから起動されるなら`libexec/`にする。
- `scripts/`と`libexec/`のPythonスクリプトは`[project.scripts]`に登録せず、PEP 723の単独実行スクリプトか、プロジェクト環境で直接起動するスクリプトとして書く。
  導入先でのModuleNotFoundErrorを防ぐため、`pytools`からのリポジトリ内インポートは配布wheelに含まれる`pytools`と`agent_toolkit`だけに限定し、同梱されない`scripts/`と`libexec/`には依存させない。
- 単純なコマンドラッパーは`scripts/new_bin_cmd.py <name> <command...>`で`bin/<name>`と`bin/<name>.cmd`の対を生成する。
- 起動頻度の高いフックやstatusline相当のスクリプトは、Windowsでの`uv run`の起動の費用を考え、ネイティブバイナリ化を第一候補にする（先例は`rust/claude-statusline/`）。
- `rust/`配下は`rust/<クレート名>/`の単位でCargoクレートとして置き、書き方は`agent-basics:coding-standards/references/rust.md`に従う。

公式の`claude`・`codex`は、同名の関数・エイリアス・スクリプトやPATHの順序で置き換えず、独自の処理は`opus`などの補助コマンドに置く。

## Linux/Windowsのペアファイル

片方のOSだけが古い挙動のまま残らないよう、ファイル名の対応するもう一方を特定してから着手し、両方を同じ変更で直す。

- 差は、プラットフォーム固有の記法と作法だけにする。
  書き方は`agent-basics:coding-standards/references/powershell.md`と`agent-basics:coding-standards/references/bash.md`に従う。
- 新しいペアは両方を同時に足し、OSごとの配布の制御が要るなら`.chezmoiignore`へ除外の設定を足す。
- PowerShellでBOMなしUTF-8のテキストを出す時は`System.Text.UTF8Encoding`のインスタンスを使う（`install-claude.ps1`の`$script:utf8NoBom`）。
- `.sh.tmpl`の`set`のオプションは`.chezmoi-source/run_after_post-apply.sh.tmpl`に合わせる。
- 実行できる側は実際に動かし、直接実行できない側は構文を確かめ、両者の結果を分けて示す。
  両方のパスを`.claude/skills/develop-dotfiles/references/verification-execution.md`の短い検証に渡す。
  Windowsの実OSの動作は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「Windowsだけで動く変更」、CIだけのジョブは同書「CIで持つ検証」で確かめる。

## 実装規約

### 作業ツリーを特定する

- dotfilesの作業ツリーの位置は`pytools._internal.common.find_dotfiles_root()`で取得する（`None`の扱いは呼び出し元が決める）。
  CIや別配置環境での解決失敗を防ぐため、`~/dotfiles`の固定パスや`Path(__file__)`からの階層数計算は使わず`find_dotfiles_root()`を使う。
  `pytools`をインポートできないPEP 723スクリプトだけは`Path(__file__)`を起点にする。
  `CHEZMOI_WORKING_TREE`の読み取りは対象外とする。
- bash、PowerShell、JSON、chezmoiテンプレートの`~/dotfiles`の固定パスは`install.sh`のクローン先を前提にしている。
  該当は`.chezmoi-source/dot_bashrc`、`share/claude_settings_json_managed.win32.json`、`bin/lab-bg`などである。
  クローン先の前提を変えるときはこれらもそろえる。
- ファイルの走査・複製・移動と、失敗した項目の数え方は`pytools/_internal/file_ops.py`を使い、コマンドごとに書かない。
- Claude Codeに依存しない共通処理は`pytools/_internal/common.py`に置く（`find_dotfiles_root()`、`run_subprocess()`、`atomic_write_*()`、`format_cli_error()`など）。
  ファイルの置き換えと子プロセスの停止は、直しが全部の所へ届くよう`agent_toolkit/_common`の`atomic_file.py`と`process_tree.py`を使い、`common.py`は案内とログだけを足す。
  Claude Code固有の定数と`run_claude()`は`pytools/_internal/claude_common.py`に置く。
  関数を新しく作る前に既存の公開APIを確かめる（努力目標）。

### エンコーディングと失敗時の案内

- `bin/`配下の`*.cmd`はCP932（Shift_JIS）である。
  書き込みツールで編集するときは`agent-basics:coding-standards/SKILL.md`「文字の扱い」に従い、ASCII文字だけの修正は`sed -i`で行う。
- 非ASCII文字を標準出力・標準エラーへ書くPythonのCLIは、開始時に両ストリームを`io.TextIOWrapper`でUTF-8かつ`errors="replace"`に再構成する（英語版Windowsなどで既定の文字コードに依存すると、日本語の出力で停止するため）。
  再構成を通さずに出すログと標準出力の文面は、`str.encode("cp932")`が成功する文字に収める（U+20BB7などの一部の漢字、em dash、en dash、`✓`、`•`は使わない）。
- 外部コマンドの失敗をエラーメッセージ、例外、警告へ変えるときは、`format_cli_error()`の結果（標準エラーと標準出力の併記、両方が空なら終了コード、実行できなければその旨）を含める。
  終了コードだけでは原因と復旧の操作が伝わらないためである。
  接続不能などの環境の異常（`systemctl --user`がユーザーマネージャーに接続できない、など）は、対象サービスの状態と区別して環境側の問題として復旧手順を案内する。

### post_applyによる配布・撤去

- `pytools/post_apply.py`の各ステップの`run`は`PostApplyOutcome`だけを返す。
  外部ツールや依存を取得・導入できない場合は警告してスキップし、設定・リンク・配布ファイルの書き換えや撤去ができない場合は失敗の理由と次の操作を返す。
  手元の配布物から入れるClaude CodeとCodexの管理対象プラグインは、外部からの取得に当たらず、更新できない場合は失敗とする。
  先行工程で導入できなかったツールが必要な工程もスキップする。
  予期しない例外は`post_apply`が失敗として扱う。
  使用中の環境を守るために延期する場合は、利用の終了後に再実行する手段を案内する。
  結果の型は`pytools/_internal/post_apply_outcome.py`、分類の保護は`pytools/post_apply_failure_classification_test.py`にある。
  対象OSは`_StepSpec.platforms`だけで指定する。
- post_applyのステップで外部ツールがないことを理由にステップ全体を省く場合は、そのツールを同じか先行するステップで自動導入するか、`README.md`に手動の復旧手順を書く（導入先をユーザーが選ぶアプリケーションは除く）。
- post_applyが配置するファイル（ランチャー、フラグファイル、systemdユニットなど）はchezmoiの管理外である。
  配置先を変えたか処理を廃止した場合は、同じ変更で旧パスを`pytools/_internal/removed_paths.py`へ登録する。
  同名の自作ファイルを残すため、状態ファイルも含めて`_REMOVED_PATHS_IF_CONTENT`で旧配布物のSHA-256かバイト列と一致するか確かめる。
  ディレクトリは`_REMOVED_PATHS`に`empty_dir_only=True`で登録する（`~/.codex`の配布元を指すリンクはリンクだけを削除する）。
  撤去テーブル（この2つと`update_claude_settings.py`の除去テーブル）の登録日と6か月後の削除は`.claude/skills/dotfiles-repo-layout/SKILL.md`「ディレクトリ構造に関する注意点」に従う。
  登録日の有無は`pytools/removed_paths_invariant_test.py`が確かめ、期限は定期実行のAuditワークフローが14日前から報告する。

### Rustの検証

- 通常の`make test`は`rust/`配下を検証しないため、変えたクレートで`cargo fmt --check`、`cargo clippy`、`cargo test`を実行する（CIでは`rust-lint`ジョブが検証する）。
  クレートの`version`は固定のままにする（公開のタグはソースのGitツリーから決める）。

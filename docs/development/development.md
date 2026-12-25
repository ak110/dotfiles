# 開発

## 開発環境の構築手順

恒久作業ツリーの初期セットアップでは、`mise.toml`の`min_version`以降のmiseとuvを導入し、次を実行する。
uvは公式インストーラーを使用する。
uvはbootstrap自身の実行基盤であるため、ルートのmise設定では管理しない。

```bash
mise bootstrap
```

`mise bootstrap`はリポジトリ用ツールを導入し、`bootstrap`タスクでPython依存、prek hook、
コミットメッセージテンプレート、ローカルCLIを設定する。
Python依存の同期では、Makefileから継承する`UV_FROZEN=1`を解除して`uv sync --locked`を実行する。
`make setup`も同じタスクを呼ぶため、`uv.lock`が不整合な場合はどちらも失敗する。

適用内容だけを確認する場合は`mise bootstrap --dry-run`を使う。
宣言済み状態との差分は`mise bootstrap status`で確認する。

専用worktreeや回収予定の検証用複製の準備では、[develop-dotfilesの作業ツリーの準備](../../.claude/skills/develop-dotfiles/SKILL.md#作業ツリーの準備)に従ってmise trustとローカル依存を同期する。
初期セットアップは共有CLI、Git hookとcommit templateも登録するため、一時作業場所の準備には使わない。
共有CLIの導入元は、回収後も存続する恒久作業ツリーに保つ。

PowerShellスクリプトのローカル完全検証は`pwsh`と`PSScriptAnalyzer`に依存する。
未導入でも`make test`は通過し、検証の抜けはCIで担保する。
ローカルで完全検証する場合のみ`make setup-pwsh`を実行する。

## 開発コマンド

| コマンド | 用途 |
| --- | --- |
| `make format` | 整形・軽量lint・自動修正 |
| `make test` | 全チェック実行（コミット可否判定） |
| `make update` | 依存更新（リポジトリ直下の`uv.lock`と`agent-toolkit/scripts/launch.py.lock`を含む）、container内での依存導入の検証、Rustのチェックと試験。Pythonのチェックは含まないため、続けて`make test`を実行する |
| `make update-lint-tools` | textlint・markdownlint・oxlintと規則の版を更新し、新しい指摘の有無を確認 |
| `make update-mise-locks` | リポジトリ用と配布用のmise lockfileを更新 |
| `make update-actions` | GitHub Actionsのハッシュピン更新（pinact経由） |

各コマンドの詳細は`Makefile`を参照する。

対応するGitのバージョンは[Gitの対応バージョンの下限](architecture.md#gitの対応バージョンの下限)にある。

### 未commitのstatusLineを手元で試す

`update-dotfiles`は公開済みのバイナリを取得し、`rust/claude-statusline/`に未commitの変更があれば導入済みのバイナリを残す。
変更を手元で試す時は、リポジトリのルートでビルドし、導入済みのバイナリへ上書きする（Windowsでは両方の名前に`.exe`が付く）。

```sh
mise exec -- cargo build --release --locked --manifest-path rust/claude-statusline/Cargo.toml
install -m 755 rust/claude-statusline/target/release/claude-statusline ~/.local/bin/claude-statusline
```

変更を公開した後の`update-dotfiles`で、公開したバイナリへ戻る。

### CI環境のDocker再現検証

CI固有の失敗（依存ライブラリ不足など）をローカルで調査する場合、CIワークフローが使用する
コンテナーイメージを起動し、専用ボリュームへ複製したソースでパッケージインストール・依存関係同期を試行する。
作業ツリーのルートから次を実行する。
元の作業ツリーは読み取り専用で渡し、隔離したXDG領域はコンテナーの専用ボリューム内に作る。

rootで書き込み可能なホストのbind mountを渡すと、生成物がroot所有で残り、実行中のOSアカウントで回収できなくなることがある。
ホストへ書き込む必要がある場合は`--user "$(id -u):$(id -g)"`で起動する。
正当なroot実行では、所有者と回収方法を確認した上で警告を受けたまま実行できる。

```bash
docker run --rm -it --user root \
  --mount "type=bind,src=$PWD,dst=/source,readonly" \
  --mount type=volume,dst=/work \
  --env XDG_CONFIG_HOME=/work/.xdg/config \
  --env XDG_STATE_HOME=/work/.xdg/state \
  --env XDG_CACHE_HOME=/work/.xdg/cache \
  --env XDG_DATA_HOME=/work/.xdg/data \
  -w /work --entrypoint bash ghcr.io/ak110/pyfltr:latest
```

コンテナー内で次を実行してから、`/work`で調査する。
未コミットの内容を含めて複製し、Git管理情報とホストの仮想環境は持ち込まない。
Git履歴を必要とする調査では、この複製に代えて`/work`へ対象リポジトリをcloneする。

```bash
set -o pipefail
mkdir -p "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME" "$XDG_DATA_HOME"
tar -C /source --exclude=.git --exclude=.venv --exclude=.claude/worktrees -cf - . | tar -C /work -xf -
uv sync --frozen
```

パッケージの導入などのroot作業はコンテナーと専用ボリューム内に限る。
診断ファイルを持ち帰る場合は、コンテナーを終了する前に、別のホスト端末で `docker ps` から対象のコンテナーIDを確認する。
読み取るファイルだけを引数で指定し、`docker exec` の出力をホストのシェルで保存する。
たとえば、更新コマンドの診断がコンテナーのXDG状態領域にある場合は、次のように保存する。
`CONTAINER_ID` を確認したIDに、`diagnostic_dir` を実行者が管理する既存の一時ディレクトリに置き換える。

```bash
diagnostic_log=$(mktemp "${diagnostic_dir:?}/update-dotfiles.XXXXXXXX")
docker exec CONTAINER_ID cat /work/.xdg/state/agent-toolkit/update-dotfiles.log > "$diagnostic_log"
```

リダイレクトはホスト側で行うため、保存先のファイルの所有者はホストの実行者になる。
`docker exec` が失敗した場合は、空または不完全な保存結果を診断として扱わない。
`exit`でコンテナーを終了すると、`--rm`によりコンテナーと匿名ボリュームを回収する。
ホストへ持ち帰った診断は、確認が済んだら保存した実行者が回収する。

## サプライチェーン攻撃対策

ロックファイル尊重・公開待機・ピン留め運用・脆弱性検知の4点を貫徹する。

- ロックファイル尊重: Python依存は`Makefile`とCIが常時有効化する`UV_FROZEN=1`により、`uv.lock`を再resolveせず使用する。
  mise管理ツールはルートと配布用設定に対応する2つの`mise.lock`を優先する。
  textlint・markdownlint・oxlintは`pnpm-lock.yaml`の版を使い、`pnpm-workspace.yaml`の設定がチェックの起動時に導入をそろえる
- 公開待機: Python依存は`pyproject.toml`の`exclude-newer`、mise管理ツールは`mise.toml`の`minimum_release_age`、lintツールは`pnpm-workspace.yaml`の`minimumReleaseAge`が定める期間を公開から経た版だけを採用する
- ピン留め運用: GitHub Actionsはコミットハッシュで固定し、pinactで更新を管理する
- 脆弱性検知: dotfilesは実行可能なコマンドラインツール群を配布するため、依存がエンドユーザーの実行環境へ
  波及する。
  Dependabot alertsを有効化し、自動修正PRの作成（Dependabot security updates）は
  無効化する方針を採用する。
  Python依存は`.github/workflows/audit.yaml`の`uv audit`、Rust依存は同じworkflowの`cargo-audit`で定期に監査し、Rustの検出内容はActionsの「Rust依存の監査」ログで確認する。
  Dependabot alertsの未解決分は自動コードレビュー監査（`atk review-audit pending`）で取得し、削除済みマニフェストに
  紐づく誤検知は却下し、実在する脆弱性は依存更新へ回す。
  AWIは起票しない。
  Code Scanning由来のアラートはこの処理の対象に含めない

鍵やトークンの混入は、commit時に`gitleaks`がステージした差分から探して止める。
試験用の値などの誤検出は、その行へ`gitleaks:allow`のコメントを付けて通す。
採否の根拠は[秘匿値の検出を足した理由](audit-records-agent-readiness.md#秘匿値の検出を足した理由)にある。

設定値の詳細は`Makefile`・`.github/workflows/*.yaml`・`.pre-commit-config.yaml`（prekが読む
設定ファイルで、ファイル名自体は変更しない）を参照する。
エンドユーザー向けの説明は[公開直後のパッケージを避ける](../guide/dotfiles-options.md#公開直後のパッケージを避ける)にある。

## 依存のバージョン指定を変えるときの検証

`pyproject.toml`の`dependencies`または`override-dependencies`でパッケージのバージョン指定を変更した場合、
`uv lock`・`uv sync`・`uv run`の成功だけでは配布時の依存解決の成立を確認できない。
`override-dependencies`による上書きは本リポジトリの依存解決にのみ適用され、配布物のメタデータには含まれない。
上書き設定が適用されない状態で依存解決が成立することを
`uvx --exclude-newer "1 day" --from . dirsize --help`で実際に動かして確かめる。
この`uvx`コマンドはエンドユーザーの環境と同じ方法で配布物の依存を解決する。
そのため、上書き設定を前提としたバージョン指定を検出できる。
`uvx`は`pyproject.toml`の`[tool.uv]`を読まず`exclude-newer`が適用されない。
公開待機を維持するため`--exclude-newer`を明示する。
`dirsize`は`[project.scripts]`が登録するコマンドのうち標準ライブラリだけに依存し副作用を持たないため代表として用いる。
本リポジトリのコマンドはいずれも`--version`を受理しないため`--help`を用いる。
ただし、この方法で解決できるのは、配布物のメタデータが宣言する実行時依存に限る。
開発用の依存グループだけに適用される上書きは観測できない。
`make test`は`uvx`が解決する独立した環境で各種チェックツールを起動し、配布時の依存解決を経由しないため、上書き設定を前提としたバージョン指定の不整合は検出しない。
動作確認が失敗した場合は原因を確認する。
通信障害・パッケージ索引の障害・ビルド環境の不備など、バージョン指定以外の原因を解消して再度動かして確かめる。
変更したバージョン指定が原因で依存を解決できないと確認した場合は、配布物をインストールできなくなるため、
変更後のバージョン指定は採用しない。

`override-dependencies`の追加・変更は開発環境の依存解決にも影響する。
上書きによって開発用の依存グループが要求するバージョンを満たせなくなると、その依存を使う
開発用ツールが起動しなくなる。
前段のどの手順もこの不成立を観測しない。
上書きを追加または変更した場合は、`uv lock`で変更をロックファイルへ反映したうえで、
上書き対象のパッケージへ依存する開発用ツールを`uv run --locked <ツール名> --help`のような
軽量な指定で起動し、終了コードが0であることを実際に確認する。
`--locked`は`uv.lock`が変更されないことを表明する指定であり、
ロックファイルへ未反映の変更が残っている場合にこの確認を失敗させる。
開発用ツールを起動できない状態のまま許容する場合は、影響範囲・許容する理由・解除条件を
`pyproject.toml`の該当する`override-dependencies`の設定に付けるコメントへ残す。

バージョン指定を変更する場合は、変更後に`uv lock`でロックファイルへ反映する。
バージョン指定の変更後と、特定パッケージのバージョンを引き上げられるかを判断する場合は、
`uv tree --locked --universal --all-groups --invert --package <名前>`で逆依存を全件列挙する。
`--frozen`はロックファイルを更新せず、バージョン指定の変更前に生成された依存関係を観測し得るため用いない。
列挙した逆依存は実行時依存と開発用依存へ分けて確認する。
実行時依存へ到達する場合、依存解決の成立だけでは上書きしたパッケージのAPIに関する機能上の非互換を
観測できない。
そのAPIを読み込む呼び出し箇所を特定し、最小の実行または対応するテストで検証する。
各逆依存がPyPIの`requires_dist`で課す制約も個別に確認する。
依存解決は複数制約の連立であり、上限制約と他の逆依存が課す下限の共通部分が空である場合は成立しない。

`uv lock`は制約が緩んでも既存のロック内容を保持し、自動ではバージョンを上げない。
特定パッケージの引き上げは`--upgrade-package <名前>`、全体更新は`--upgrade`を指定する。
制約を変更したのにバージョンが変わらない場合は、他の依存の制約が原因だと決めつける前に、再解決の範囲を確認する。

## リリース手順

release branch（`release/<名前>`）の作成、`master`へのリリースPRの作成・マージ、マージ後の取り込みと検収は、`release-dotfiles`スキル（`.claude/skills/release-dotfiles/SKILL.md`）が定める。
リリース運用の方針と経緯は[concepts-workflows.md](concepts-workflows.md)の「developとmasterのリリース運用」、branchの設計は[design-release.md](design-release.md#developとmasterのbranch)にある。

### rulesetの更新手順

`master`のbranch rulesetは`master-release-pr`という固定名の1件だけを使い、bypass主体を空にし、PR経由の更新、会話threadの解決、最新の`master`を含む必須check、削除禁止およびforce push禁止を設定する。
必須checkは`common-checks / required / result`、`plugin-version`、`Dependency Review`の3つとする。
今の一覧は`gh api repos/ak110/dotfiles/rulesets/21524717`で読む。
`common-checks.yaml`が`master`に入るまでは、前の名前が並んでいるのが正しい。
切り替えは、`.claude/skills/release-dotfiles/SKILL.md`「`rust/`のバイナリの公開と必須checkを切り替える最初の便」に当たる便だけで行い、ほかの時に合わせない（早く変えると、新しい名前のcheckを出さないPRがマージできなくなる）。

1. ruleset一覧には個別ref条件が含まれないため、同名候補の完全なIDを取得した後に個別GETで対象repository、branch rulesetおよび`refs/heads/master`を確認する。
   候補が0件なら作成し、1件なら完全IDへPUTし、複数件・取得失敗・対象不一致なら設定を変えない。
2. 個別GETで、応答の完全IDが`21524717`、`source`が`ak110/dotfiles`、`target`が`branch`、条件が`refs/heads/master`であることを確かめる。
   その完全IDを送信前後の個別GETとPUTのURLパス`repos/ak110/dotfiles/rulesets/21524717`へ固定する。
3. 更新の本文はmanaged-tempの中のJSONファイルへ保存し、送信前に読み戻す。
   トップレベルキーが`name`、`target`、`enforcement`、`bypass_actors`、`conditions`、`rules`のいずれかで`id`を含まないこと、`refs/heads/master`条件、必須check名を確かめる。
4. 確かめた同じファイルを`gh api --method PUT --input <検証したJSONファイルの絶対パス> repos/ak110/dotfiles/rulesets/21524717`へ渡す。
   擬似端末の標準入力を本文の搬送に使わない（本文が欠落した場合に更新未成立と適用結果不確定を区別できないため）。
5. 更新要求が失敗したら、追加のPUTの前に個別GETで再取得する。
   現行状態が更新前と完全に一致し、送るJSONファイルが検証時から変わっておらず、失敗の原因が本文の搬送でファイル入力へ是正できると確かめた場合だけ、同じ本文の再送を1回だけ許す。
   現行状態を取得できない、更新前と一致しない、更新後の確認が期待値と一致しない場合は再送せず、更新前状態と現行状態を保持して続行できない理由を返して終える。
   すべての失敗を一律に再送禁止にする案は、更新が成立していないことを再取得で確定できる場合まで工程を止めるため採らない。

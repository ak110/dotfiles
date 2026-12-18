# 開発

## 開発環境の構築手順

恒久作業ツリーの初期セットアップでは、mise 2026.8.8以降とuvを導入し、次を実行する。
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
| `make update` | 依存更新（リポジトリ直下の`uv.lock`と`agent-toolkit/scripts/launch.py.lock`を含む）、lock更新後のcontainer依存導入検証と全テスト |
| `make update-mise-locks` | リポジトリ用と配布用のmise lockfileを更新 |
| `make update-actions` | GitHub Actionsのハッシュピン更新（pinact経由） |

各コマンドの詳細は`Makefile`を参照する。

CIの`pytest (3.15)`は、Ubuntu公式パッケージのGit 2.34.1（最低対応バージョン）で通常のテストを実行する直下pytestの結果を集約する。
agent-toolkit本体の対象テストは、同じ最低Gitを使うtoolkitの分割ジョブでも実行する。
ローカルでは環境変数`AGENT_TOOLKIT_TEST_GIT`へGitの実行ファイルの絶対パスを指定して同じテストを実行できる。

### CI環境のDocker再現検証

CI固有の失敗（依存ライブラリ不足など）をローカルで調査する場合、CIワークフローが使用する
コンテナーイメージを起動し、専用ボリュームへ複製したソースでパッケージインストール・依存関係同期を試行する。
作業ツリーのルートから次を実行する。
元の作業ツリーは読み取り専用で渡し、隔離したXDG領域はコンテナーの専用ボリューム内に作る。

rootで書き込み可能なホストのbind mountを渡すと、生成物がroot所有で残り、実行中のOSアカウントで回収できなくなることがある。
PreToolUseは`docker`・`podman`の`run`・`create`（`container`経由を含む）でこの形を警告する。
実行ユーザー未指定も対象とし、イメージの既定USERは照会しない。
compose定義、名前付きボリューム、読み取り専用mountと非root指定は対象外とする。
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

`make update`はPython・mise・Actionsの更新に加え、Git管理下のすべての`Cargo.lock`（`rust/atk-launcher`と`rust/claude-statusline`）をCargo.tomlの制約内で更新し、それぞれのfmt・clippy・testを実行する。
定期・手動のAudit workflowはRustSecの`cargo-audit`で同じすべてのlockを監査し、検出したlockをエラーで示す。
Rustの検出内容はActionsの「Rust依存の監査」ログで確認し、脆弱性検出とツール異常はそれぞれの診断で失敗する。
Pythonの検出結果は従来どおりCode Scanningで管理する。

ロックファイル尊重・公開待機・ピン留め運用・脆弱性検知の4点を貫徹する。

- ロックファイル尊重: Python依存は`Makefile`とCIが常時有効化する`UV_FROZEN=1`により、`uv.lock`を再resolveせず使用する。
  mise管理ツールはルートと配布用設定に対応する2つの`mise.lock`を優先する
- 公開待機: Python依存は`pyproject.toml`の`exclude-newer`、mise管理ツールは`mise.toml`の`minimum_release_age`が定める期間を公開から経たものだけを採用する
- ピン留め運用: GitHub Actionsはコミットハッシュで固定し、pinactで更新を管理する
- 脆弱性検知: dotfilesは実行可能なコマンドラインツール群を配布するため、依存がエンドユーザーの実行環境へ
  波及する。
  Dependabot alertsを有効化し、自動修正PRの作成（Dependabot security updates）は
  無効化する方針を採用する。
  あわせて`.github/workflows/audit.yaml`が`uv audit`を定期実行し、
  検出結果をSARIFでCode Scanningへ送る。
  Dependabot alertsの未解決分は、`/atk-mode process-wi`が
  1回の実行ごとに行う自動コードレビュー監査（`atk review-audit pending`）で取得し、削除済みマニフェストに
  紐づく誤検知は却下し、実在する脆弱性は依存更新へ回す。
  `atk wi process-loop`では、常駐のオーケストレーターが選定の前に同じ`atk review-audit pending`を確かめ、
  1件以上か取得の失敗・解釈不能なら監査担当を起動し、全件0なら起動しない（定義は`agent-toolkit:process-wi/SKILL.md`「オーケストレーターの手順」）。
  キューが空の間も、スーパーバイザーが定期の仕事`queue`の期日（30分）に着手する候補がなければ同じ`pending`を確かめ、1件以上か取得の失敗ならオーケストレーターへ出力を渡す。
  手順は`agent-toolkit:process-loop/references/upkeep.md`「キューの再判定（`queue`）」にある。
  どの場合もAWIは起票しない。
  Code Scanning由来のアラートは
  これらの処理の対象に含めない

設定値の詳細は`Makefile`・`.github/workflows/*.yaml`・`.pre-commit-config.yaml`（prekが読む
設定ファイルで、ファイル名自体は変更しない）を参照する。
エンドユーザー向けのグローバル設定一覧は[docs/guide/security.md](../guide/security.md)を参照する。

## MCPサーバーの起動失敗の診断

`agent-toolkit`が配布するMCPサーバー登録は、`uvx`へバージョン範囲を渡す形を維持する。
バージョン指定の形式はパッケージインデックスへの問い合わせ有無を変えない。
インデックスの応答はHTTPのキャッシュ制御に従って一定時間だけ再利用され、
その期間を過ぎるとバージョンの指定方法によらず再検証の通信が発生する。
インデックスへ再検証を求める通信に失敗すると`uvx`は標準出力へ何も書かないまま終了し、
MCPクライアントは初期化応答を得られないまま接続断となる。
完全一致のバージョン指定へ変更してもこの通信挙動は変わらないため、バージョン指定の変更を対処に用いない。
インデックスへの到達性が回復してから再試行すると、この失敗は解消する。
到達性が回復していない間は、再試行しても同じ原因で失敗する。

`uvx`がバージョン指定を解決できない場合は、終了コードと出力で原因を判別する。
公開待機の設定により指定したバージョンが除外された場合は終了コード1となり、`No solution found`と
`exclude-newer`が対象を限定したことを示すhintを出力する。
この場合は待機期間の経過後に同じ指定で解決できる。
インデックスへ到達できない場合は終了コード2となり、再試行回数と接続エラーを出力する。
この場合は前項のとおり到達性の回復を待つ。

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
リリース運用の方針と経緯は[concepts-workflows.md](concepts-workflows.md)の「developとmasterのリリース運用」、branchの設計は[design-release-branches.md](design-release-branches.md)にある。

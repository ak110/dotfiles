# 運用機能: 補完キャッシュとstatusline

## 対話シェル起動時のbash補完のキャッシュ

対話シェルは補完定義を得るためにコマンドごとの子プロセスを起動する。
起動回数が多く対話シェルの起動時間の大半を占めるため、生成結果をキャッシュへ保存して次回以降は読み込みだけで済ませる。
保存先は`${XDG_CACHE_HOME:-~/.cache}/dotfiles/bash-completion/<コマンド名>.bash`とする。
キャッシュは、存在しない場合と、生成元の実行ファイルがキャッシュより新しい場合に再生成する。
生成に失敗した場合はキャッシュを保存せず、そのコマンドの補完も読み込まずに続行する。
生成コマンドを変更した場合はキャッシュへ反映されないため、`~/.cache/dotfiles/bash-completion`を削除して再生成する。

## claude-statuslineの開発ビルドの導入

現在のブランチが`develop`で、`rust/claude-statusline/`に`origin/master`との差分がある場合は、解決済みのmiseから開発用の実行ファイルをビルドする。
作業ツリーを解決できない場合、Git管理下でない場合、`develop`以外のブランチである場合、差分がない場合、
または開発用のビルドに必要なmiseが見つからない場合は、GitHub Releaseから取得する。
Gitの状態だけで開発ツリーと判定すると、ビルド手段を持たない環境で同じ状態が成立したときにstatuslineの導入そのものが止まるためである。
`develop`で`origin/master`を解決できない場合は取得へ切り替えず、後処理を失敗させる。
差分にはコミット済み、ステージ済み、未ステージの変更と、Gitのignore対象外である同じパス配下の未追跡ファイルを含める。
ビルド、成果物の読み込み、既存バイナリの原子的な置換に失敗した場合は、既存バイナリを保持したまま後処理を失敗させる。
開発ビルドの導入失敗後も後続の後処理は継続し、最終終了コードは1とする。
GitHub Releaseからの取得は、作業ツリーの`rust/claude-statusline/Cargo.toml`のversionに対応する`statusline-v<version>`のReleaseを名指しする。
`develop`で差分があり開発用のビルドに切り替えられない場合は、`origin/master`のversionを使う。
作業ツリーの現在のbranchの上流（Gitのupstream追跡branch）が`origin/master`で、対応するReleaseがない（HTTP 404）場合は、リリース手順がマージ前の公開を保証するため手順の不備とし、既存バイナリを保持したまま後処理を失敗させる。
上流が`origin/master`以外（`origin/develop`など）の作業ツリーでは、公開前のversionを指すことがあるため、既存バイナリを保持して通知だけを出す。
接続失敗・タイムアウト・HTTP 429・5xxは有限回（合計4回、待機は1秒からの指数）再試行し、再試行の後も続けば非致命として既存バイナリを保持する。

取得したReleaseは、タグと内容のSHA-256を`~/.local/bin/.claude-statusline.release`へ記録し、同じタグで導入済みのバイナリの内容が一致すれば取得を省く。
開発用の実行ファイルへ置き換える前にこの記録を消し、開発用の実行ファイルをリリース済みの実行ファイルとして扱わないようにする。

## claude-statusline配布バイナリのビルド来歴を検証する

GitHub Releaseから取得したバイナリが、公開タグのコミットからビルドされたことを検証できる。
release branch（`release/<名前>`）へのpushで動く `ci.yaml` がそのコミットをビルドして来歴を署名する。
`release-statusline.yaml` は成功した同じCI実行からバイナリを取得し、`master`へのマージより前に、そのコミットに付けたタグのReleaseへ公開する。

GitHub CLIを `gh auth login` または `GH_TOKEN` で認証する。
dotfilesのcheckoutで、`tag` に検証するReleaseのタグを指定して実行する。

```bash
(
  set -e
  tag='statusline-vX.Y.Z'
  git fetch https://github.com/ak110/dotfiles.git "refs/tags/$tag"
  source_sha=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
  gh release download "$tag" --repo ak110/dotfiles --pattern 'claude-statusline-x86_64-*'
  for asset in claude-statusline-x86_64-unknown-linux-gnu claude-statusline-x86_64-pc-windows-msvc.exe; do
    gh attestation verify "$asset" --repo ak110/dotfiles \
      --signer-workflow ak110/dotfiles/.github/workflows/ci.yaml \
      --source-digest "$source_sha"
  done
)
```

両方の検証が成功したことを出力で確かめる。
[リポジトリの証明一覧](https://github.com/ak110/dotfiles/attestations)も参照できる。
来歴証明の導入前に公開したリリースは対象外であり、`update-dotfiles` の取得処理は変更しない。

## mypyのキャッシュ

配布する`.bashrc`は保存先を指定せず、旧設定の`$HOME/.cache/mypy`を継承した場合だけ`MYPY_CACHE_DIR`を解除する。
別の保存先を指定していれば、その値を使う。
指定がなければpyfltrはworktreeごとに保存先を決め、依存が一致する別のworktreeのキャッシュを排他で読めるときは初回だけ複写する。

配布前から動く親プロセスの環境は変わらない。
旧設定が残るシェルでは`unset MYPY_CACHE_DIR`を実行し、tmuxや常駐の`atk serve`は旧設定のない環境から再起動する。
旧共有先の`~/.cache/mypy`は、旧設定を継承したプロセス、mypyの直接起動、ユーザーの明示指定のどれも使っていないと確かめてから削除できる。

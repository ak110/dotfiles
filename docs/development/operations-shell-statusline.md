# 運用機能: 補完キャッシュとstatusline

## 対話シェル起動時のbash補完のキャッシュ

補完定義を得るためのコマンドごとの子プロセスが対話シェルの起動時間の大半を占めるため、生成結果をキャッシュして次回以降は読み込みだけで済ませる。
生成コマンドの変更はキャッシュの再生成の条件に入らないため、変更した場合は`${XDG_CACHE_HOME:-~/.cache}/dotfiles/bash-completion`を削除して再生成する。
再生成の条件と保存先は`.chezmoi-source/dot_bashrc`の`_dotfiles_load_completion`にある。

## claude-statusline配布バイナリのビルド来歴を検証する

GitHub Releaseから取得したバイナリが、公開タグのコミットからビルドされたことを検証できる。
`develop`かrelease branch（`release/<名前>`）へのpushで動く`ci.yaml`が、そのコミットをビルドして来歴を署名する。
`release-rust-binaries.yaml`は、成功した同じCI実行からバイナリを取得し、そのコミットに付けたタグのReleaseへ公開する。

ReleaseはクレートのGitツリーごとに試験版と正式版がそれぞれ最大1つあり、`develop`からは`claude-statusline-develop-`で始まる試験版、release branchからは`claude-statusline-`で始まる正式版を、`master`へのマージより前に公開する。
コミットから求める時、タグの末尾のOIDは`git rev-parse <コミット>:rust/claude-statusline`の出力である。
2026年12月25日までのReleaseのタグは`statusline-v<版>`で、同じ手順で検証できる。

GitHub CLIを `gh auth login` または `GH_TOKEN` で認証する。
dotfilesのcheckoutで、`tag` に検証するReleaseのタグを指定して実行する（タグは`gh release list --repo ak110/dotfiles`で選ぶ）。

```bash
(
  set -e
  tag='claude-statusline-<GitツリーのOID>'
  git fetch https://github.com/ak110/dotfiles.git "refs/tags/$tag"
  source_sha=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
  gh release download "$tag" --repo ak110/dotfiles --pattern 'claude-statusline-x86_64-*'
  for asset in claude-statusline-x86_64-unknown-linux-gnu claude-statusline-x86_64-pc-windows-msvc.exe; do
    gh attestation verify "$asset" --repo ak110/dotfiles \
      --signer-workflow ak110/dotfiles/.github/workflows/ci.yaml \
      --source-digest "$source_sha" --limit 1000
  done
)
```

同じバイナリは複数のコミットの来歴を持つため、`--limit`で全件を取得し、Releaseのコミットの来歴があることを確かめる。
両方の検証が成功したことを出力で確かめる。
[リポジトリの証明一覧](https://github.com/ak110/dotfiles/attestations)も参照できる。
来歴証明の導入前に公開したリリースは対象外であり、`update-dotfiles` の取得処理は変更しない。

## atk-launcher配布バイナリのビルド来歴を検証する

手順は「claude-statusline配布バイナリのビルド来歴を検証する」と同じで、次の名前だけが違う。

- タグ: `atk-launcher-<GitツリーのOID>`（試験版は`atk-launcher-develop-`で始まる）。
- タグのOID: `git rev-parse <コミット>:rust/atk-launcher`の出力。
- 配布物: `atk-launcher-x86_64-unknown-linux-musl`と`atk-launcher-x86_64-pc-windows-msvc.exe`。

## mypyのキャッシュの旧設定の解除

配布する`.bashrc`は、旧設定の`$HOME/.cache/mypy`を継承した場合だけ`MYPY_CACHE_DIR`を解除する。
配布前から動く親プロセスの環境は変わらないため、次を行う。

- 旧設定が残るシェルでは`unset MYPY_CACHE_DIR`を実行し、tmuxや常駐の`atk serve`は旧設定のない環境から再起動する。
- 旧共有先の`~/.cache/mypy`は、旧設定を継承したプロセス、mypyの直接起動、ユーザーの明示指定のどれも使っていないと確かめてから削除できる。

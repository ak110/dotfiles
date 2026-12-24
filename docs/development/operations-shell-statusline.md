# 運用機能: 補完キャッシュとstatusline

## 対話シェル起動時のbash補完のキャッシュ

補完定義を得るためのコマンドごとの子プロセスが対話シェルの起動時間の大半を占めるため、生成結果をキャッシュして次回以降は読み込みだけで済ませる。
生成コマンドの変更はキャッシュの再生成の条件に入らないため、変更した場合は`${XDG_CACHE_HOME:-~/.cache}/dotfiles/bash-completion`を削除して再生成する。
再生成の条件と保存先は`.chezmoi-source/dot_bashrc`の`_dotfiles_load_completion`にある。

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
      --source-digest "$source_sha" --limit 1000
  done
)
```

両方の検証が成功したことを出力で確かめる。
[リポジトリの証明一覧](https://github.com/ak110/dotfiles/attestations)も参照できる。
来歴証明の導入前に公開したリリースは対象外であり、`update-dotfiles` の取得処理は変更しない。

## atk-launcher配布バイナリのビルド来歴を検証する

atk-launcherのReleaseは、クレートのGitツリーごとに試験版と正式版がそれぞれ最大1つあり、`develop`へのpushからは`atk-launcher-develop-`で始まる試験版、release branchへのpushからは`atk-launcher-`で始まる正式版を公開する。
来歴を署名するのは、そのコミットをビルドした`ci.yaml`である。
検証するタグは`gh release list --repo ak110/dotfiles`で選ぶ（試験版なら`atk-launcher-develop-<GitツリーのOID>`）。
コミットから求める時、OIDは`git rev-parse <コミット>:rust/atk-launcher`の出力である。
GitHub CLIの認証は、前の節と同じ前提である。
Releaseが指すコミットを`gh release view`の`targetCommitish`で得て、次のとおり検証する。

```bash
(
  set -e
  tag='atk-launcher-<GitツリーのOID>'
  source_sha=$(gh release view "$tag" --repo ak110/dotfiles --json targetCommitish --jq .targetCommitish)
  gh release download "$tag" --repo ak110/dotfiles --pattern 'atk-launcher-x86_64-*'
  for asset in atk-launcher-x86_64-unknown-linux-musl atk-launcher-x86_64-pc-windows-msvc.exe; do
    gh attestation verify "$asset" --repo ak110/dotfiles \
      --signer-workflow ak110/dotfiles/.github/workflows/ci.yaml \
      --source-digest "$source_sha" --limit 1000
  done
)
```

同じバイナリは複数のコミットの来歴を持つため、`--limit`で全件を取得し、Releaseのコミットの来歴と照合する。
両方の検証が成功したことを出力で確かめる。

## mypyのキャッシュの旧設定の解除

配布する`.bashrc`は、旧設定の`$HOME/.cache/mypy`を継承した場合だけ`MYPY_CACHE_DIR`を解除する。
配布前から動く親プロセスの環境は変わらないため、次を行う。

- 旧設定が残るシェルでは`unset MYPY_CACHE_DIR`を実行し、tmuxや常駐の`atk serve`は旧設定のない環境から再起動する。
- 旧共有先の`~/.cache/mypy`は、旧設定を継承したプロセス、mypyの直接起動、ユーザーの明示指定のどれも使っていないと確かめてから削除できる。

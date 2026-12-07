# リリースの実行例と公開先

GLATasksの既存Deploy先: `aws.tqzh.tk` 上の `https://glatasks.tqzh.tk/`。

`releaser` の実装は `pytools/releaser.py` にある。
引数なしの判定は採番・タグ再利用・公開を起動しない。
実施のサブコマンドではdefault branch・未commitを点検し、未pushのcommitがあればpushする。
固定対象のCIを待ち、 `release.yaml` を起動して同じコミットの結果を検収した後に、上流branchへfast-forwardする。

## Releaseの送受信の実装例

`release.yaml` を使うリポジトリはlc・gv・glatasks・pyfltr・pytilpackである。
`expected_sha` は必須の文字列入力で、 `EXPECTED_SHA` へ `${{ inputs.expected_sha }}`、 `RELEASE_BRANCH` へ既定ブランチ名を設定する。
checkoutのrefは `${{ github.sha }}` となる。

```bash
set -euo pipefail
if [[ ! ${EXPECTED_SHA:-} =~ ^[0-9a-f]{40}$ ]] ||
   [[ "$EXPECTED_SHA" != "$GITHUB_SHA" ]] ||
   [[ "$GITHUB_REF" != "refs/heads/$RELEASE_BRANCH" ]]; then
    echo "期待したコミットまたは既定ブランチとReleaseイベントが一致しません。" >&2
    exit 1
fi
```

# リリースの実行例と公開先

## 本番の配備先

| プロジェクト | 配備先 | 反映の手順と確認 |
| --- | --- | --- |
| `glatasks` | `aws.tqzh.tk`上の`https://glatasks.tqzh.tk/` | リリースワークフローのDeploy。healthcheckの成功を確かめる |
| `aws-www`（前段のnginx） | `aws.tqzh.tk`の`~/aws-www` | 取り込みとプッシュの後、`ubuntu@aws.tqzh.tk`で`git pull --ff-only && make deploy`を実行し、`https://aws.tqzh.tk/`と`https://glatasks.tqzh.tk/`の応答を確かめる。失敗したら、変更を取り消すコミットをプッシュして同じ手順で戻す。接続はeuryaleから行う |

## `releaser`の動作

`releaser` の実装は `pytools/releaser.py` にある。
引数なしの判定は採番・タグ再利用・公開を起動しない。
pyfltrとpytilpackのPyPI照会は、タグのコミットにある`pyproject.toml`の`[project].name`とタグのバージョンで行う。
配布名を読めない、対象外の名前である、または照会に失敗した場合は、要否を確定せず、表示された未確認箇所を調べる。
安定版タグがない場合も、新旧両方のPyPI配布名と他の公開先に既存成果物がないと確認できた場合に限って初回と表示する。

実施のサブコマンドでは既定ブランチ・未コミットを点検し、未プッシュのコミットがあればプッシュする。
固定対象のCIを待ち、 `release.yaml` を起動して同じコミットの結果を検収した後に、上流ブランチへfast-forwardする。

## Releaseの送受信の実装例

`release.yaml` を使うリポジトリはlc・gv・glatasks・pyfltr・pytilpackである。
`expected_sha` は必須の文字列入力で、 `EXPECTED_SHA` へ `${{ inputs.expected_sha }}`、 `RELEASE_BRANCH` へ既定ブランチ名を設定する。
チェックアウトのrefは `${{ github.sha }}` となる。

```bash
set -euo pipefail
if [[ ! ${EXPECTED_SHA:-} =~ ^[0-9a-f]{40}$ ]] ||
   [[ "$EXPECTED_SHA" != "$GITHUB_SHA" ]] ||
   [[ "$GITHUB_REF" != "refs/heads/$RELEASE_BRANCH" ]]; then
    echo "期待したコミットまたは既定ブランチとReleaseイベントが一致しません。" >&2
    exit 1
fi
```

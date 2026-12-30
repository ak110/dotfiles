# リリースの実行例と公開先

## 本番の配備先

| プロジェクト | 配備先 | 反映の手順と確認 |
| --- | --- | --- |
| `glatasks` | `aws.tqzh.tk`上の`https://glatasks.tqzh.tk/` | リリースワークフローのDeploy。healthcheckの成功を確かめる |
| `aws-www`（前段のnginx） | `aws.tqzh.tk`の`~/aws-www` | 取り込みとプッシュの後、`ubuntu@aws.tqzh.tk`で`git pull --ff-only && make deploy`を実行し、`https://aws.tqzh.tk/`と`https://glatasks.tqzh.tk/`の応答を確かめる。失敗したら、変更を取り消すコミットをプッシュして同じ手順で戻す。接続はeuryaleから行う |

## 公開とリリースのコマンドの書式

引数はこのとおりで足りる（`--help`は、断られた時だけ読む）。
`verify-command`・`publish-candidate`・`wait-ci`の書式は`agent-toolkit:publish-changes/SKILL.md`「プッシュ前」「CIの待機」にある。

```sh
# 要否の判定（読み取りだけ）と、リリースの実行
releaser
releaser <patch|minor>
# run IDの分かるrunを1件だけ待つ（間隔は15秒以上）
gh run watch <run ID> --repo <所有者/名前> --exit-status --interval 15
# dotfilesのmasterのリリースをdevelopへ戻す（--accepted-headは、含めてよい未プッシュの取り込みがある時だけ付ける）
atk run-script merge-release -- --target-worktree <統合先の絶対パス> --release-head <masterの完全OID> --upstream-head <origin/developの完全OID> --accepted-head <統合先HEADの完全OID>
```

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

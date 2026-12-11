# CIの接続・入出力仕様

## 公開先に対応するCI定義の候補

| 公開先 | 判定する定義と不在の根拠 |
| --- | --- |
| GitHub | 対象commitの`.github/workflows`の直下にある、拡張子が`.yml`か`.yaml`のblobが候補。`git ls-tree -r <対象commit> -- .github/workflows`でオブジェクトの種類とパスを取得でき、終了コード0で候補が0件なら不在。READMEやサブディレクトリの中のYAML、ツリーオブジェクトは候補外 |
| GitLab | 対象プロジェクトの有効な設定が指すCI設定ファイルと、Auto DevOpsの状態が対象。標準の`.gitlab-ci.yml`に加え、独自の`ci_config_path`が指す同じプロジェクト・別プロジェクト・外部URLの設定と、継承を含むAuto DevOpsの有効状態が判定材料。有効な定義がなく、Auto DevOpsも無効と確定したときだけ不在 |

GitLabの参照先: [Projects API](https://docs.gitlab.com/api/projects/)、[独自CI設定](https://docs.gitlab.com/ci/pipelines/settings/#specify-a-custom-cicd-configuration-file)、[Auto DevOps](https://docs.gitlab.com/topics/autodevops/)。

## 接続先の判定

`wait_ci.py`は`--ref`で指定した宛先のブランチかタグの短縮名を、GitHubでは`gh run list --branch`へ、GitLabでは`glab ci list --ref`へ渡す。
`--baseline`での待機と再起動はbaselineの保存値を使うため、これらを省く。
`--forge gitlab`を明示して`--repo`のホストを省いた場合は、`GITLAB_HOST`、`GITLAB_URI`、`GL_HOST`の順に使い、どれも設定していなければglabの設定を使う。

## wait_ciの起動例

baselineの作成（更新refごと）:

```text
atk run-script wait-ci -- --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref> \
  --write-baseline <managed-tempの新しいディレクトリ>/<更新refごとに一意なファイル名>.json
```

push前のbaselineがない場合と、他の主体がpushしたcommitを待つ場合:

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSONの絶対パス> --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref>
```

GitLabで既に明示起動した実行を待つ場合は、起動応答の実行IDを指定する。
同じリポジトリ・ref・完全SHAを確認して、その実行と子を待つ。
認可を確認した公開先の実リポジトリはホスト付きで `--repo` へ、宛先の完全refは `--ref` へ渡す。
pushを伴う場合、`<source-ref>` には今回送信したrefspecの左辺を渡す。
pushせずブランチを指定して起動した場合は、起動応答の実行IDと、その応答に含まれる完全SHAを使う。
起動応答に完全SHAがないときは、同じGitLabのプロジェクトで[そのIDのパイプラインを個別照会する](https://docs.gitlab.com/api/pipelines/#retrieve-a-single-pipeline)。
応答の `id` と `ref` が今回の実行IDと起動時のブランチに対応することを確かめ、応答の `sha` を使う。
完全SHAと対象の一致を確認できなければ未検収とする。
現在のブランチ先端や別の実行からSHAを補わない。
pushなしの場合は、こうして得た完全SHAを `--wait-sha` と `--source-ref` の両方に渡す。
再開では同じ待機記録を使う。
`--wait-sha` の形式で再開するときも、元の `--repo`・`--ref`・`--source-ref`・`--wait-sha`・`--pipeline-id` を渡す。
APIの接続先やprotocolを別に設定している場合は、GitのHTTP・HTTPS URLではなく、例のようにAPI側のホスト付きプロジェクト名を渡す。
GitのHTTP・HTTPS URLを渡すと、そのURLの接続先とprotocolでAPI設定を上書きする。

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSON> \
  --repo gitlab.example.test/team/project --forge gitlab --ref refs/heads/main \
  --source-ref <source-ref> --pipeline-id 42
```

対象と一致するbaselineがあれば、`--baseline <baselineの絶対パス> --sha <40桁のSHA> --pipeline-id <実行ID>` を使える。
baselineに含まれる実行は今回の対象としない。
途中の失敗報告や中断からは、同じ待機記録と同じ実行IDで再開する。
実行を作り直した場合は、元の待機記録を使わない。
初回のIDを誤指定したと起動応答で確認したときは、元の記録を変更しない。
`--wait-sha` の場合は新しい `--failure-record` を用意し、正しいIDを指定する。
`--baseline` の場合は、IDを固定する前に保ったbaselineの複製を使う。
その複製がなければ起動後にbaselineを取り直さず、新しい待機専用記録と `--wait-sha` に切り替える。
照会の一時的な失敗だけを理由に、IDを変更してはならない。

## wait_ciの終了コード

| 終了コード | 意味 |
| --- | --- |
| 0 | CI通過 |
| 1 | すべてのrunが終わり、CIが失敗した。報告済みのものを含む失敗ジョブの全体を出力する（GitHubの失敗ジョブには取れた範囲で試験名とログの保存先を添える。下の注を参照） |
| 2 | タイムアウト |
| 3 | forge CLIの実行の失敗か、対象のリポジトリ・refの特定の失敗 |
| 4 | runが未登録 |
| 5 | CI定義がなく、監視の対象がない |
| 6 | 未報告の新しい失敗を検出し、実行中のrunかjobが残っている。GitHubの失敗ジョブには終了コード1と同じものを添える |
| 7 | コマンドの引数の誤り |
| 8 | GitLab CI Lintで対象commit・refへのpushではパイプラインが生成されず、完全な照会で今回の監視対象もないと確定した（CI実行対象外） |
| 130 | 処理の中断 |

添える項目は場合で異なる。
ログを取得でき、pytestの要約（`FAILED`・`ERROR`の行）があれば試験名とログの保存先を出す。
要約がなければ試験名の代わりに抜き出せなかった理由と、jobのエラーの注記（最大3件。依存jobの結果を集約するjobなら、その旨の注記で別の試験の失敗でないと分かる）とログの保存先を出す。
ログの取得の失敗・期限切れでは理由だけを出し、保存先は出さない。
次の操作は、保存済みのログを取り直させずにその所在を読む案内とし、保存できなかった失敗jobにはjob単位の取得を、失敗jobの分からないrunにだけrun単位の照会を示す。
エージェント環境の`atk`は標準出力（失敗jobの一覧）を終了後にまとめて出すため、次の操作（標準エラー）が一覧より先に表示されることがある。
runだけの失敗とGitLabでは何も添えない。

## 私設GitLabのCLI失敗からの回復の照会例

実行IDの指定があれば、一覧ではなく個別照会で元の実行を確かめる。
プロジェクト、ref、完全SHA、IDが一致したときだけ、その実行と、同じプロジェクト内のbridgeから得た子をたどる。
同じSHAの別IDや照会の欠落を成功としない。

```sh
curl --cacert "${GITLAB_CA_CERT}" -H "PRIVATE-TOKEN: ${GITLAB_TOKEN}" \
  "${API_BASE_URL}/api/v4/projects/<project-id>/pipelines/<pipeline-id>"
curl --cacert "${GITLAB_CA_CERT}" -H "PRIVATE-TOKEN: ${GITLAB_TOKEN}" \
  "${API_BASE_URL}/api/v4/projects/<project-id>/pipelines/<pipeline-id>/bridges?per_page=100&page=<page>"
```

実行IDの指定がない場合だけ次の一覧を使う。
ジョブの照会は照合した実行IDについて行う。

```sh
curl --cacert "${GITLAB_CA_CERT}" -H "PRIVATE-TOKEN: ${GITLAB_TOKEN}" \
  "${API_BASE_URL}/api/v4/projects/<project-id>/pipelines?sha=<完全SHA>&per_page=100&page=<page>"
curl --cacert "${GITLAB_CA_CERT}" -H "PRIVATE-TOKEN: ${GITLAB_TOKEN}" \
  "${API_BASE_URL}/api/v4/projects/<project-id>/pipelines/<pipeline-id>/jobs?include_retried=false&per_page=100&page=<page>"
```

## 失敗ログ取得の例

- GitHubのジョブログ: `gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`
- GitHubのジョブ一覧: `gh run view <run ID> --repo <OWNER>/<REPO> --json jobs`
- GitHubの実行時間とジョブ構成: `gh run view <run ID> --json startedAt,updatedAt,jobs`（実時間は `updatedAt - startedAt`）
- `gh run view --log-failed`は64KiBを超える行以降を欠いても終了コード0を返す場合がある
- runの実行中に確定した失敗jobは、`gh run view <run ID> --json jobs`の`conclusion`で見つけ、上のジョブログのAPIで取る（`gh run view --log-failed`と`--job <ID> --log`はrun全体の終了までログを返さない）
- `wait-ci`の失敗ジョブのログの保存先は`--failure-record`（または`--baseline`）の隣の`<記録名>.logs/`、指定がなければmanaged-tempの新しいディレクトリ（取得の上限は1ジョブ30秒・合計60秒で、超えたジョブは試験名を未取得とし終了コードを変えない）

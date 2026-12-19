# CIの接続・入出力仕様

`atk run-script wait-ci`の起動例・終了コード・失敗ログ取得方法を示す。

## wait_ciの起動例

baseline作成（push前）:

```text
atk run-script wait-ci -- --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref> --write-baseline <managed-tempの新ディレクトリ>/<ref名>.json
```

baselineなし・他主体pushのSHA待機:

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSONの絶対パス> --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref>
```

GitLab明示起動パイプラインの待機:

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSON> --repo gitlab.example.test/team/project --forge gitlab --ref refs/heads/main --source-ref <source-ref> --pipeline-id 42
```

## wait_ciの終了コードと失敗ログ取得

- 終了コード: `0`通過、`1`失敗確定、`2`タイムアウト、`3`CLI失敗、`4`run未登録、`5`CI定義なし、`6`途中失敗検出（残ジョブ稼働中）、`7`引数誤り、`8`CI実行対象外、`130`中断。
- GitHub失敗ジョブログは切り詰めを避けるため`gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`または`wait-ci`の保存ログディレクトリから読む。

# CIの接続・入出力仕様

## 公開先に対応するCI定義の候補

| 公開先 | 判定する定義と不在の根拠 |
| --- | --- |
| GitHub | 対象commitの`.github/workflows`直下の`.yml`/`.yaml` blob（`git ls-tree -r <対象commit> -- .github/workflows`終了0かつ0件で不在。README・サブディレクトリ・treeは候補外） |
| GitLab | 有効設定が指す`.gitlab-ci.yml`または独自`ci_config_path`（同・別プロジェクト・外部URL）と継承込みAuto DevOps（両方無効確定時のみ不在） |

GitLab参照先: [Projects API](https://docs.gitlab.com/api/projects/)、[独自CI設定](https://docs.gitlab.com/ci/pipelines/settings/#specify-a-custom-cicd-configuration-file)、[Auto DevOps](https://docs.gitlab.com/topics/autodevops/)。

## 接続先の判定

- `wait_ci.py`は`--ref`短縮名をGitHubの`gh run list --branch`、GitLabの`glab ci list --ref`へ渡す（`--baseline`時は保存値を使用）。
- `--forge gitlab`でホスト省略時は`GITLAB_HOST`・`GITLAB_URI`・`GL_HOST`・glab設定の順に解決する（glabにホスト名登録＋別ポート`api_host`がある環境で404が出たら登録ホスト名形式`gitlab.example.test/team/project`を使う）。
- 既存`--baseline`や`--failure-record`再開時は保存された`--repo`表記を変えず、接続指定変更が要るときは同一プロジェクト・ref・完全SHA・実行IDを確認して新規`--failure-record`＋`--wait-sha`＋`--pipeline-id`を使う。

## wait_ciの起動例

baseline作成（更新refごと）:

```text
atk run-script wait-ci -- --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref>   --write-baseline <managed-tempの新しいディレクトリ>/<更新refごとに一意なファイル名>.json
```

baselineなし・他主体push待ち:

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSONの絶対パス> --repo <owner/repo> --forge github --ref <destination-ref> --source-ref <source-ref>
```

GitLab明示起動済みパイプライン待機:

```sh
atk run-script wait-ci -- --wait-sha <40桁のSHA> --failure-record <待機専用JSON>   --repo gitlab.example.test/team/project --forge gitlab --ref refs/heads/main   --source-ref <source-ref> --pipeline-id 42
```

一時的な照会失敗だけで実行IDを変えず、初回ID誤指定を起動応答で確認したときだけ元記録を残して未使用記録（またはID固定前baseline複製）で開始し直す。

## wait_ciの終了コード

| 終了コード | 意味 |
| --- | --- |
| 0 | CI通過 |
| 1 | 全run終了かつCI失敗（全失敗ジョブと、GitHubでは取得範囲の試験名・注記最大3件・ログ保存先を出力） |
| 2 | タイムアウト |
| 3 | forge CLI実行失敗または対象リポジトリ・ref特定失敗 |
| 4 | run未登録 |
| 5 | CI定義不在で監視対象なし |
| 6 | 未報告の新規失敗を検出し実行中run/jobが残存（GitHub添付項目は1と同じ） |
| 7 | コマンド引数誤り |
| 8 | GitLab CI Lintでパイプライン非生成かつ監視対象なし確定（CI実行対象外） |
| 130 | 処理の中断 |

## 失敗ログ取得の例

- GitHubジョブログ: `gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`（`--log-failed`や`--job <ID> --log`は64KiB欠落や全体終了待ちがあるため使わない）
- ジョブ一覧と所要時間: `gh run view <run ID> --repo <OWNER>/<REPO> --json startedAt,updatedAt,jobs`（実時間は`updatedAt - startedAt`）
- `wait-ci`保存先: 記録ファイル隣の`<記録名>.logs/`またはmanaged-temp新ディレクトリ（1ジョブ30秒・合計60秒上限）

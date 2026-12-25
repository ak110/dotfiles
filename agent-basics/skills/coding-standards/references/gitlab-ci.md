# GitLab CI

`.gitlab-ci.yml`の設計・検証と私設GitLabへの`glab`照会でバージョン差誤認・意図しないジョブ発火・証明書エラー停止を防ぐ基準を示す。

## バージョン・Tier確認と`rules:changes`

- 新規・改訂の多いキーワードは対象バージョンの公式資料（[GitLab.com既定](https://docs.gitlab.com/ci/yaml/)、Self-Managedは`glab api version --hostname <host>`で確認した[アーカイブ](https://docs.gitlab.com/archives/)）と`Tier`・`Offering`・API定義で確かめる。
  `enterprise`はエディション判定であり`Tier`と区別し、YAML一覧不在だけでAPI設定可と推測しない。
- `compare_to`なしの`rules:changes`は新規ブランチや非プッシュパイプラインで常にtrueになる（[公式仕様](https://docs.gitlab.com/ci/yaml/#ruleschanges)）。
  差分比較では`compare_to`を指定し除外ジョブは先頭に`when: never`を置き、タグプッシュは`CI_PIPELINE_SOURCE`が`push`になるため`CI_COMMIT_TAG`で判定する。

## lint / 検証

- ローカル反復には`gitlab-ci-local`等を活用し、最終確認は対象GitLab本体の[CI Lint API](https://docs.gitlab.com/api/lint/)（`/api/v4`）で行う。
  任意YAMLは`POST /projects/:id/ci/lint`、既存構成は`GET`と`content_ref`/`dry_run_ref`で静的チェックと`dry_run: true`の生成シミュレーションを区別する。
- 生成シミュレーションは指定refへのプッシュイベントとしてのみ動くため、検証報告には使ったYAML・ref・プッシュのシミュレーションである旨を明記し、未再現のMRやスケジュール実行を検証済みと扱わない（未接続環境では設定案とlint入力を返し接続環境で判定する）。

## 自己署名証明書の私設GitLabで`glab`がTLS検証エラーを返す場合

- `tls: failed to verify certificate`発生時は信頼できる入手元のCAファイルを`glab config set ca_cert <path> --host <host>`で設定する。
  接続先と認証は履歴漏洩を防ぐため環境変数`GITLAB_HOST`・`GITLAB_TOKEN`で渡す。
- CAファイルを入手できない場面では、MITM耐性低下の影響を示してユーザーの認可を得たときに限りホスト単位で一時的に`skip_tls_verify`を使い、使用報告とともに照会後すぐ元へ戻す。

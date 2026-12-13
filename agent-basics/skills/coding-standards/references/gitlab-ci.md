# GitLab CI

本書は`.gitlab-ci.yml`を書く・直す・検証する時と、私設GitLabへの`glab`の照会がTLS検証エラーになった時に、GitLab CIに固有の誤りを避けて正しく保守しやすい成果物にするための基準と、その仕様と例を持つ。

- 新しいキーワード、改訂の多いキーワード、構文が不確かな項目は、対象のバージョンの公式資料で確かめてから使う。
  GitLab Self-Managedでは`glab api version --hostname <対象ホスト>`の応答の`version`を確認し、[公式の版別資料](https://docs.gitlab.com/archives/)から該当するメジャー・マイナー版を開く。
  オンライン版にない場合は同ページのオフライン版を使う。
- 機能の説明ページの`Tier`（Free・Premium・Ultimate）は使える契約、`Offering`（GitLab.com・GitLab Self-Managed・GitLab Dedicated）は使える提供形態を示す。
  導入先で使えるかは`Tier`と`Offering`、YAMLで書けるかは対象版の「CI/CD YAML syntax reference」、APIで設定できるかは対象版のエンドポイントの定義で、それぞれ確かめる。
  キーワードの一覧に載らないことだけで、APIで設定できると判断しない。
- 同じ応答の`enterprise`はエディションの判定に使い（`false`はCommunity Edition）、契約の`Tier`とは区別する。

## `rules:changes`とスケジュール実行

- `compare_to`を指定しない`rules:changes`は新しいブランチと、タグ・スケジュール・手動などpushイベントを伴わないパイプラインで常にtrueになる（[公式仕様](https://docs.gitlab.com/ci/yaml/#ruleschanges)）。
- 差分で比べるときは`rules:changes:compare_to`で比較元を指定し、実行から外すジョブは`rules`の先頭に`when: never`の条件を置く。
- タグのpushの`CI_PIPELINE_SOURCE`は`push`のため、タグは`CI_COMMIT_TAG`で判定する（[種別の判定](https://docs.gitlab.com/ci/jobs/job_rules/#ci_pipeline_source-predefined-variable)）。

## lint / 検証

- ローカルでしか見つからない問題を確かめるか反復を短くできる場合は、[`gitlab-ci-local`](https://github.com/firecow/gitlab-ci-local)などを先に使う。
- 構成の最終確認は対象のGitLab本体のCI Lintで行う。
  `include`を含む静的チェックと、変数や`workflow`を評価するパイプライン生成のシミュレーションを区別する。
  APIの基点は`/api/v4`で、メソッド・パス・引数は対象版の「CI Lint API」で確かめる。
  - 任意のYAMLは`POST /projects/:id/ci/lint`の`content`へ全文を渡す。
    `dry_run`を省くと静的チェックだけを行う。
    生成を確認するときは`dry_run: true`にし、`ref`に対象のブランチかタグを指定する。
  - プロジェクトにある構成は`GET /projects/:id/ci/lint`で確認する。
    `content_ref`に構成のコミット・ブランチ・タグを指定する（省くと既定ブランチの先頭を使う）。
    生成を確認するときは`dry_run=true`に加え、シミュレーションのブランチかタグを`dry_run_ref`に指定する。
  - 生成シミュレーションはどちらも指定refへのpushイベントとして動く（17.11.0と2026年12月12日時点の実装で確認）。
    refを選んでもイベントは変わらないため、同じrefでのマージリクエスト・スケジュールなどのパイプラインは再現しない。
- 検証結果には、使ったYAML（送信したファイルとその版、または構成のref）と静的チェック・生成シミュレーションの別を記す。
  シミュレーションでは使ったrefと、イベントがpushであることも示す。
  スケジュールなど再現していないイベントやジョブの実行結果は、検証済みとしない。
- GitLabに接続できない環境では、検討した設定と本体のlintへ渡す入力を返し、構文の判定はGitLabへ接続できる環境で行う。

## 自己署名証明書の私設GitLabで`glab`がTLS検証エラーを返す場合

`glab`が`tls: failed to verify certificate`を返したときは、次を設定してCIの状態を照会する。

- 信頼できる経路で取得したCAファイルを`glab config set ca_cert <CAファイル> --host <host>`で指定する。
  CAファイルを入手できない場合は、TLS検証を省くことの影響を示して認可を得たときに限り、ホスト単位で一時的に`skip_tls_verify`を設定する。
  使ったことを報告し、照会を終えたら元に戻す。
- 接続先と認証は、環境変数`GITLAB_HOST=<host>`と`GITLAB_TOKEN=<token>`で指定する。
  トークンはシェルやコマンドの実行履歴に残さない。

TLS検証を省くと中間者攻撃（MITM）への耐性が下がる。

## 仕様と例

### 公式仕様

以下はGitLab.com向けの既定版へのリンク。
Self-Managedでは対象版の同じページを開く（例：[17.11のCI Lint API](https://archives.docs.gitlab.com/17.11/api/lint/)）。

- [キーワードの全リファレンス](https://docs.gitlab.com/ci/yaml/)
- [事前定義変数](https://docs.gitlab.com/ci/variables/predefined_variables/)
- [CI Lint API](https://docs.gitlab.com/api/lint/)

`rules:changes`に`compare_to`がない場合、新規ブランチやpushを伴わないパイプラインでtrueになる。
タグのpushの`CI_PIPELINE_SOURCE`も`push`である。

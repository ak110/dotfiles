# GitLab CIの仕様と例

## 公式仕様

- [キーワードの全リファレンス](https://docs.gitlab.com/ci/yaml/)
- [事前定義変数](https://docs.gitlab.com/ci/variables/predefined_variables/)
- [CI Lint API](https://docs.gitlab.com/api/lint/)

`rules:changes`に`compare_to`がない場合、新規ブランチやpushを伴わないパイプラインでtrueになる。
タグのpushの`CI_PIPELINE_SOURCE`も`push`である。

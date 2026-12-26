# Copilotレビュー指摘の事後監査の起動と受領

```text
起動対象: copilot-review-audit.subagent.md
```

## 起動と受領

マージ済みまたは公開対象のPRに付いたGitHub Copilot等の自動レビュー指摘とDependabot警告を回収し、対応要否を判定する手順を定める。

`atk review-audit pending --repo <owner/repo>`の結果（同じ契機の取得分は再利用）で3件数がすべて0なら監査を省く。
機能無効・権限不足は未取得として報告する。
1件以上か取得・解釈失敗なら、`role`に`copilot-review-audit`を指定して選定と並行して起動し、公開候補に影響し得る監査は公開前に処置を確定する。
返却の却下結果はAPI成功・番号一致・`state=dismissed`を確かめ、要修正は同じ実行で直すかAWIへつなぐ。
修正済みのバージョン（`first_patched_version`）のないアラートを待つAWIには、frontmatterに`alert_keys: github-dependabot:<番号>`（複数はカンマ区切り）を書き、既存のAWIが待っていれば`atk wi edit`でそこへ足す。
この値があり、AWIが未完了の間は、`pending`は修正済みのバージョンが出るまでそのアラートを出さない。

## 入力

<!-- input-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `pending取得結果`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:copilot-review-audit:end -->

- `pending取得結果`: 事前取得した未判定指摘JSONの絶対パス、または`なし`。

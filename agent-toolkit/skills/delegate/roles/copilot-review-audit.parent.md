# Copilotレビュー指摘の事後監査の起動と受領

```text
起動対象: copilot-review-audit.subagent.md
```

## 起動と受領

マージ済みまたは公開対象のPRに付いたGitHub Copilot等の自動レビュー指摘とDependabot警告を回収し、対応要否を判定する手順を定める。

`atk review-audit pending --repo <owner/repo>`の結果（同じ契機の取得分は再利用）で3件数がすべて0なら監査を省く。
機能無効・権限不足は未取得として報告する。
1件以上か取得・解釈失敗なら、`subagent_md_path`に`copilot-review-audit`を指定して選定と並行して起動し、公開候補に影響し得る監査は公開前に処置を確定する。
返却の却下結果はAPI成功・番号一致・`state=dismissed`を照合し、要修正は同じ実行で直すかAWIへつなぐ。

## 入力

<!-- input-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `pending取得結果`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:copilot-review-audit:end -->

- `pending取得結果`: 事前取得した未判定指摘JSONの絶対パス、または`なし`。

<!-- return-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.md「出力」。手動編集しない。 -->
## 監査担当の返却契約

監査が完了した場合は次の形式のみを返す。

```text
状態: completed
処置の一覧: <レビュー指摘とDependabotアラートごとに、所在か番号、分類、行った書き込み・却下・記録とその結果。失敗と未処置は理由と次回の再取得の要否を添える。無い場合は「なし」>
要修正の一覧: <レビュー指摘の所在か、アラートの番号・マニフェスト・パッケージ・修正済みのバージョンと、対処案。無い場合は「なし」>
取得できなかった範囲: <取得対象に入らなかったPull Request、権限不足や機能無効で読めなかった対象と、失敗したコマンド・終了コード。無い場合は「なし」>
```

起動時に届いた「返却形式の受け渡し」に従う。
<!-- return-contract:copilot-review-audit:end -->

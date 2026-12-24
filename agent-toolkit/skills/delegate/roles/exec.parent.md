# レーン担当の起動と受領

```text
起動対象: exec.subagent.md
```

`process-wi`のレーン計画・実装・実行レビュー・統合準備、または個別実装・レビュー修正・CI修正を担う役割`exec`の起動契約を示す。

## 入力

<!-- input-contract:exec:start -->
<!-- 生成元: skills/delegate/roles/exec.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `担当種別`、`引き継ぎ記録先`、`書込担当一覧`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 条件付きの必須入力名（`担当種別`が`レーン担当`の時）: `所有登録`、`統合先worktree`、`統合先branch`
- 条件付きの必須入力名（`担当種別`が`実装担当`の時）: `対象WI`、`実装範囲`
- 任意入力名: `レーン識別子`、`所有登録`、`統合先worktree`、`統合先branch`、`固有指示`、`上流投入結果`、`再開位置`、`レビュー指摘管理表`、`レビュー参考意見`
- 任意入力名: `CI記録`、`環境構築`、`先行調査記録`、`対象WI`、`実装範囲`

- 定型の継続指示（`send_message`）:
  - `レビュー指摘の対応をせよ`
    - 必須: `レビュー指摘管理表`
    - 任意: `レビュー参考意見`

<!-- input-contract:exec:end -->

`書込担当一覧`は起動時に必ず渡す。
統合の入力（`統合区分`、`実行レビュー済みHEAD`、`AWI終了区分`、起動後に加わった書込担当を含む`書込担当一覧`、任意の`完成条件証拠`・`プロジェクト固有の公開後の操作の順序`）はレーン担当が統合の時に自分で決めるため、委譲元は統合の前に追送しない。

`atk lane create`で用意した専用worktreeを`cwd`とし、`subagent_md_path: "exec"`で起動する（対象リポジトリのpushは委譲元が担い、`atk lane handoff`の一時ブランチのpushとprivate-notesのWI/計画更新はレーン担当が行う）。

## 起動

`agents_server`の`start`で`subagent_md_path`に`exec`を指定して起動する。

## 読込表

- 相報告（`integrated`・`blocked`）と終了の返却（`統合完了`・`引き渡し完了`）を検収する前は、`agent-toolkit:process-wi/SKILL.md`「進行の観測」を読む。
  `引き渡し完了`は`agent-toolkit:process-wi/references/integration.md`「公開担当の場所へ渡し終えた報告（引き渡し完了）の受領」で確かめる。
- レビュー修正や局所修正を検収する前は、`agent-toolkit:exec-review/references/fix.md`を読む。

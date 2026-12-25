# レーン担当の起動と受領

```text
起動対象: exec.subagent.md
```

`process-wi`のレーンの計画から取り込みまで、または個別実装・レビュー修正・CI修正を担う役割`exec`の起動契約を示す。

## 入力

<!-- input-contract:exec:start -->
<!-- 生成元: skills/delegate/roles/exec.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `担当種別`、`引き継ぎ記録先`、`書込担当一覧`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 条件付きの必須入力名（`担当種別`が`レーン担当`の時）: `所有登録`、`統合先worktree`、`統合先branch`
- 条件付きの必須入力名（`担当種別`が`実装担当`の時）: `対象WI`、`実装範囲`
- 任意入力名: `レーン識別子`、`所有登録`、`統合先worktree`、`統合先branch`、`固有指示`、`再開位置`、`レビュー指摘管理表`、`CI記録`、`対象WI`、`実装範囲`

- 定型の継続指示（`send_message`）:
  - `レビュー指摘の対応をせよ`
    - 必須: `レビュー指摘管理表`
    - 任意: なし

<!-- input-contract:exec:end -->

`書込担当一覧`は起動時に必ず渡す。
`固有指示`には、その仕事だけの事情（目的、確かめ済みの事実、並行する担当との境目、WIと違えて扱う点）だけを書く。
担当が読む手順書にあることは書かない。
`レーン担当`には`agent-toolkit:process-wi/references/lane.md`が届く。
ほかの担当種別には`agent-toolkit:delegate/references/exec-worker.md`が届き、pushやレビューをしないこと、試験の絞り方、commitの作り方もそこにある。
WIごとの扱いなど取り込みの指定はレーン担当が自分で決めるため、委譲元は取り込みの前に追送しない。

`atk lane create`で用意した専用worktreeを`cwd`とし、`role: "exec"`で起動する（対象リポジトリのpushは委譲元が担い、`atk lane submit`の一時ブランチのpushとprivate-notesのWI/計画更新はレーン担当が行う）。

## 起動

`agents_server`の`start`で`role`に`exec`を指定して起動する。

## 読込表

- 終了の返却（`取り込み完了`・`取り込み待ち`・`続行できない区分`）を検収する前は、`agent-toolkit:process-wi/SKILL.md`「進行の観測」を読む。
  `取り込み待ち`は`agent-toolkit:process-wi/references/integration.md`「取り込み待ちのレーンの受領」で確かめる。
- レビュー修正や局所修正を検収する前は、`agent-toolkit:exec-review/references/fix.md`を読む。

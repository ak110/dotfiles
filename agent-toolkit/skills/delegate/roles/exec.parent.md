# レーン担当の起動と受領

```text
起動対象: exec.subagent.md
```

`process-wi`のレーン計画・実装・実行レビュー・統合準備、または個別実装・レビュー修正・CI修正を担う役割`exec`の起動契約を示す。

## 入力

<!-- input-contract:exec:start -->
<!-- 生成元: skills/delegate/roles/exec.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `担当種別`、`引き継ぎ記録先`、`書込担当一覧`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 条件付きの必須入力名（`担当種別`が`レーン担当`の時）: `所有登録`、`統合先worktree`、`統合先branch`
- 条件付きの必須入力名（`担当種別`が`実装担当`の時）: `対象WI`、`実装範囲`
- 任意入力名: `選定結果の出力先ファイル`、`レーン識別子`、`所有登録`、`統合先worktree`、`統合先branch`、`固有指示`、`上流投入結果`、`再開位置`、`レビュー指摘管理表`
- 任意入力名: `レビュー参考意見`、`CI記録`、`環境構築`、`先行調査記録`、`対象WI`、`実装範囲`

- 定型の継続指示（`send_message`）:
  - `レビュー指摘の対応をせよ`
    - 必須: `レビュー指摘管理表`
    - 任意: `レビュー参考意見`

<!-- input-contract:exec:end -->

`書込担当一覧`は起動時に必ず渡す。
統合の入力（`統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、起動後に加わった書込担当を含む`書込担当一覧`、任意の`完成条件証拠`・`プロジェクト固有の公開後の操作の順序`）はレーン担当が統合の時に自分で決めるため、委譲元は統合の前に追送しない。

`atk lane create`で用意した専用worktreeを`cwd`とし、`subagent_md_path: "exec"`で起動する（対象リポジトリのpushは委譲元が担い、`atk lane handoff`の一時ブランチのpushとprivate-notesのWI/計画更新はレーン担当が行う）。

## 起動

`agents_server`の`start`で`subagent_md_path`に`exec`を指定して起動する。

## 読込表

- 相報告（`integrated`・`blocked`）と終了の返却（`統合完了`・`引き渡し完了`）を検収する前は、`agent-toolkit:process-wi/SKILL.md`「進行の観測」を読む。
  `引き渡し完了`は`agent-toolkit:process-wi/references/integration.md`「公開担当の場所へ渡し終えた報告（引き渡し完了）の受領」で確かめる。
- レビュー修正や局所修正を検収する前は、`agent-toolkit:exec-review/references/fix.md`と`agent-toolkit:exec-review/references/conditions.md`を読む。

<!-- return-contract:exec:start -->
<!-- 生成元: skills/delegate/references/exec-worker.md「出力」。手動編集しない。 -->
## レーン担当の返却契約

`実装担当`と`CI修正担当`は、すべてのcommitと変更範囲の検証を終えたら次の形式だけを返す。
`レビュー修正担当`は、`所有登録`の有無によらず`agent-toolkit:exec-review/references/fix.md`「修正の完了報告」の形式だけを返す。
`レーン担当`は、相の区切りを`agent-toolkit:process-wi/references/lane.md`「レーンの相の報告」で報告し、次の形式は自分の実行レビューの入力に使う。
共通の返却契約は、起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産・通知の文面の生成元の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は画面差分や画面仕様変更がある場面で必須とし（既存仕様変更は全呼び出し元への適用有無、通知変更は既存通知との比較を含め、非該当なら省略可）、終了結果では担当モデル・起動候補・物理記録から観測した`engine`・`model`・`effort`と未確認値を区別する。
<!-- return-contract:exec:end -->

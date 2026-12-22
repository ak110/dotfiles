# 事象単位の調査の委譲と探索の分担

既存不良の根本原因・類似範囲・再発防止を独立した調査担当（`defect-investigation`）へ切り出す契約を示す。

## 調査担当の起動契約

```text
起動対象: defect-investigation.subagent.md
```

### 入力

<!-- input-contract:defect-investigation:start -->
<!-- 生成元: skills/delegate/roles/defect-investigation.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `対象の不良`、`引き継ぎ記録先`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:defect-investigation:end -->

- `対象の不良`: 仮説を混ぜず、事象・期待契約・実結果・発生条件・ログパス・対象commit・再現手順を渡す。
- `引き継ぎ記録先`: managed-temp配下の記録ファイル絶対パス。

<!-- return-contract:defect-investigation:start -->
<!-- 生成元: skills/delegate/roles/defect-investigation.subagent.md「出力」。手動編集しない。 -->
### 調査担当の返却契約

調査が完了したら、次の形式のみを返却する。

```text
状態: completed
分析記録: <詳細な分析を保存したファイルの絶対パス>
期待: <起きるはずだったことと、その期待が正しく必要である根拠。見直した場合はその結果>
原因: <`agent-basics:bugfix`「記録」の `原因:` に従う>
構造: <`agent-basics:bugfix`「記録」の `構造:` に従う>
対策: <無くす・単純にする・直す・足すのどれか、変更する対象と内容。構造を無くす案と比較して採った理由>
回帰防止: <修正前後で使う試験・検査の案、または行わない理由>
類似見直し: <検索の式と件数、該当した対象ごとの処置。探索の範囲と限界、独立走査を適用した場合の担当識別子と起点の検出の有無>
確認: <修正後に確かめる観測と方法>
再発: <`agent-basics:bugfix`「7つの問い」の問い6で対策が既にあった場合だけ。前回の対策の所在と種類、効かなかった理由、今回の対策が原因にどう作用するか>
再発防止: <採る策は`原因の除去`・`入力の制限`・`判断の集約`・`設計`・`自動検出`・`確認項目`・`文書`のどれかの語で始め、採用する策と防ぐ害。採らない場合は`非欠陥`・`被覆`・`所有範囲外`・`見送り`のどれかの区分名で始めて理由。同じ害への既存の対策の検索結果>
```

各欄はbugfixの「記録」に従い、`再発`の欄は条件が成立しない場合は行ごと省く。

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
<!-- return-contract:defect-investigation:end -->

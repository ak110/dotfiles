# 不具合の調査担当の起動と受領

```text
起動対象: defect-investigation.subagent.md
```

## 起動

既存不良の根本原因・類似範囲・再発防止を、独立した調査担当へ切り出す。
`subagent_md_path`に`defect-investigation`を指定する。

## 入力

<!-- input-contract:defect-investigation:start -->
<!-- 生成元: skills/delegate/roles/defect-investigation.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `対象の不良`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:defect-investigation:end -->

- `対象の不良`: 仮説を混ぜず、事象・期待契約・実結果・発生条件・ログパス・対象commit・再現手順を渡す。

<!-- return-contract:defect-investigation:start -->
<!-- 生成元: skills/delegate/roles/defect-investigation.subagent.md「出力」。手動編集しない。 -->
## 調査担当の返却契約

調査が完了したら、次の形式のみを返却する。

```text
状態: completed
分析記録: <詳細な分析を保存したファイルの絶対パス>
期待: <`agent-basics:bugfix`「記録」の `期待:` に従う>
原因: <`agent-basics:bugfix`「記録」の `原因:` に従う>
構造: <`agent-basics:bugfix`「記録」の `構造:` に従う>
対策: <`agent-basics:bugfix`「記録」の `対策:` に従う>
回帰防止: <`agent-basics:bugfix`「記録」の `回帰防止:` に従う>
類似見直し: <同じ困りごとが起きる経路と、同じ原因で生じた他の箇所。探していない範囲>
確認: <修正後に確かめる観測と方法>
再発: <`agent-basics:bugfix`「`再発:`の行」に従う>
再発防止: <採る策は`原因の除去`・`入力の制限`・`判断の集約`・`設計`・`自動検出`のどれかの語で始め、採用する策と防ぐ害。採らない場合は`非欠陥`・`被覆`・`所有範囲外`・`見送り`のどれかの区分名で始めて理由。同じ害への既存の対策の検索結果>
```

まだ直していないため、`対策`・`回帰防止`・`再発防止`には行う案を書く。
`再発`は、問い6で対策が既にあった場合だけ書き、なければ行ごと省く。

起動時に届いた「返却形式の受け渡し」に従う。
<!-- return-contract:defect-investigation:end -->

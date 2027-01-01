# 不具合の調査担当の起動と受領

```text
起動対象: defect-investigation.subagent.md
```

## 起動

既存不良の根本原因・類似範囲・再発防止を、独立した調査担当へ切り出す。
`role`に`defect-investigation`を指定する。

## 入力

<!-- input-contract:defect-investigation:start -->
<!-- 生成元: skills/delegate/roles/defect-investigation.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `対象の不良`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:defect-investigation:end -->

- `対象の不良`: 仮説を混ぜず、事象・期待契約・実結果・発生条件・ログパス・対象コミット・再現手順を渡す。
  ユーザーの是正なら発話の原文も渡す。
  誤りを作った会話がある時は、その会話ID・ホスト・記録を読むコマンド（別のホストなら接続先を含む）を渡す。

## 受領

ユーザーの是正では、発話の問題ごとに、なぜそう作ったかと、似た箇所を探した範囲・結果を確かめる。
返った`対策`・`回帰防止`・`再発防止`は案である。
採否を決め、直してから確かめる。

# 順序レビューの起動と受領

```text
起動対象: order-review.subagent.md
```

処理の順序による失敗だけを探す役割`order-review`の起動契約を示す。
`実行レビュー`は、手順に観点を足しても、この種の失敗を見つける数が変わらなかった（過去の変更での比較で0/6件。この役割は3/6件）。

## 入力

<!-- input-contract:order-review:start -->
<!-- 生成元: skills/delegate/roles/order-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `開始時のHEAD`、`対象HEAD`

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:order-review:end -->

`実行レビュー`へ渡すものと同じコミットを書く。
変更の説明やWIは、担当がその範囲に引かれるため渡さない。

## 起動

`agent-toolkit:implement/references/pre-check.md`「順序を変える時」に当たる変更で、`実行レビュー`と一緒に、`role`に`order-review`を指定して1回起動する。

```sh
atk agents start --role order-review -C '<作業ツリー>' --param 開始時のHEAD='<完全OID>' --param 対象HEAD='<完全OID>'
```

## 受領

- 採否は、`実行レビュー`の指摘と同じ基準で決める。
  順序が起きても害が小さいものは直さない。
- 採った指摘は、その順序を毎回作る試験で確かめる（待ち時間ではなく、処理を止めて進める合図で順序を固定する）。
- 担当の`session_id`、指摘の件数、直した件数、直さない指摘の理由を、この役割を続けるかの判断材料としてWIの`## 処理結果`に書く。
- 指摘を直したら、`実行レビュー`の返却が「再レビュー: 不要」でも、直した指摘と新しい対象HEADを`検証結果のファイル`に書いて`実行レビュー`の担当に伝え、`再レビュー`の要否を尋ねる。
  `order-review`の担当の起動は、1回でよい。

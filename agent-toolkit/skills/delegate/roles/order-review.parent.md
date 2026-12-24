# 順序のレビューの起動と受領

```text
起動対象: order-review.subagent.md
```

処理の順序による失敗だけを探す役割`order-review`の起動契約を示す。
実行レビューは、手順に観点を足しても、この種の失敗を見つける数が変わらなかった（過去の変更での比較で0/6件。この役割は3/6件）。
この役割をなくすと、同じ見逃しが戻る。

## 入力

<!-- input-contract:order-review:start -->
<!-- 生成元: skills/delegate/roles/order-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `開始時のHEAD`、`対象HEAD`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:order-review:end -->

実行レビューへ渡すものと同じcommitを書く。
変更の説明やWIは、担当がその範囲に引かれるため渡さない。

## 起動

`agent-toolkit:implement/references/pre-check.md`「順序を変える時」に当たる変更で、実行レビューと一緒に、`subagent_md_path`に`order-review`を指定して1回起動する。

```sh
atk agents start --arguments '{"cwd":"<作業ツリー>","subagent_md_path":"order-review","extra_params":{"開始時のHEAD":"<完全OID>","対象HEAD":"<完全OID>"}}'
```

## 受領

- 採否は、実行レビューの指摘と同じ基準で決める。
  順序が起きても害が小さいものは直さない。
- 採った指摘は、その順序を毎回作る試験で確かめる（待ち時間ではなく、処理を止めて進める合図で順序を固定する）。
- 担当の`session_id`、指摘の件数、直した件数、直さない指摘の理由を、WIの`## 処理結果`に書く。
  この役割を続けるかを、直した件数と費用で決めるために使う。
- 指摘を直したら、実行レビューの返却が「再レビュー: 不要」でも、直した指摘と新しい対象HEADを`検証結果のファイル`に書き、実行レビューの担当に再レビューを頼む。
  実行レビューの担当は、順序の指摘を知らずに要否を返しているためである。
  この担当は起動し直さない。

<!-- return-contract:order-review:start -->
<!-- 生成元: skills/delegate/roles/order-review.subagent.md「出力」。手動編集しない。 -->
## 順序のレビューの返却契約

起動時に届いた「返却形式の受け渡し」に従い、次の形式のみを返す。
指摘は全部を、害の大きい順に番号を付けて書く。

```text
状態: completed
レビューHEAD: <対象HEADの完全OID>
指摘の件数: <0以上の整数>
<番号>. <ファイル>:<行>
  順序: <誰が何をした後に、誰が何をするか>
  結果: <起きる失敗と、困る人>
  確かめられなかった前提: <前提|なし>
```
<!-- return-contract:order-review:end -->

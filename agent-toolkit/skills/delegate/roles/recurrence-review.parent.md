# 再発防止の検収担当の起動と受領

```text
起動対象: recurrence-review.subagent.md
```

ユーザーの是正に対する`agent-basics:bugfix`記録が、形だけの注意喚起でなく原因に作用する再発防止になっているかを独立検収する契約を示す。

## 起動

`agents_server`の`start`で`subagent_md_path`に`recurrence-review`を指定して起動する。

## 入力

<!-- input-contract:recurrence-review:start -->
<!-- 生成元: skills/delegate/roles/recurrence-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `是正の記録`、`原因の観測の所在`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:recurrence-review:end -->

`subagent_md_path: "recurrence-review"`へ`是正の記録`と`原因の観測の所在`を渡して起動し、`不足`判定時は要因ごとの処置を見直して`合格`を得てから報告する。

<!-- return-contract:recurrence-review:start -->
<!-- 生成元: skills/delegate/roles/recurrence-review.subagent.md「出力」。手動編集しない。 -->
## 再発防止の検収担当の返却契約

次の形式のみを返す。
`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

```text
状態: completed
判定: <合格|不足>
要因ごとの判定: <原因・構造に挙げた要因ごとに、記録の行の引用、処置の有無、不足の理由>
種類と実施の判定: <`再発防止:`の種類の語と内容の一致、採った策の実施・引き継ぎの判定と根拠>
確認できなかった範囲: <読めなかった観測と理由。なければ「なし」>
```

`是正の記録`が読めない、または`期待:`から`確認:`までの記録を含まないときは、共通返却契約の続行できない区分と理由に必要な入力を記して返す。
<!-- return-contract:recurrence-review:end -->

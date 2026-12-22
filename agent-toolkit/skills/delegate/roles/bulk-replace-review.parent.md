# 表記の一括置換と一括置換後レビュー担当の起動

```text
起動対象: bulk-replace-review.subagent.md
```

一括置換による意味変質や期待値破壊を防ぐため、`git diff --word-diff=plain --word-diff-regex=.`の保存ファイルを独立担当へ渡して全変更箇所を検収させる。

## 入力

<!-- input-contract:bulk-replace-review:start -->
<!-- 生成元: skills/delegate/roles/bulk-replace-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `差分ファイル`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:bulk-replace-review:end -->

## 起動

`agents_server`の`start`で`subagent_md_path`に`bulk-replace-review`を指定して起動する。

## 起動と受領

`agents_server.start`（`subagent_md_path: "bulk-replace-review"`）へ`差分ファイル`を渡して起動し、返却の`読んだ変更箇所数`が差分の変更行数と一致することを確かめて問題箇所を修正する。

<!-- return-contract:bulk-replace-review:start -->
<!-- 生成元: skills/delegate/roles/bulk-replace-review.subagent.md「出力」。手動編集しない。 -->
## 一括置換後レビューの返却契約

次の固定形式のみを返却する。
`読んだ変更箇所数`は、差分中に`[-…-]`または`{+…+}`を含む行数で数える。

```text
状態: completed
未解決の指摘数: <0以上の整数>
読んだ変更箇所数: <件数>
<問題のある箇所ごとのファイルと行、観点、問題点、修正案。0件なら全件で問題が無いこと>
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
<!-- return-contract:bulk-replace-review:end -->

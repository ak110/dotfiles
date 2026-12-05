# 表記の一括置換と一括置換後レビュー担当の起動

```text
起動対象: bulk-replace-review.subagent.md
```

表記の一括置換を適用した担当は、全差分を独立した一括置換後レビュー担当に検収させ、置換で意味を変えた箇所を成果物に残さない。
置換の手順は`agent-basics:writing-standards/references/notation-rules.md`「表記の一括置換」にあり、置換の前と書き直しの前に読む。

## 入力

<!-- input-contract:bulk-replace-review:start -->
<!-- 生成元: skills/delegate/roles/bulk-replace-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `差分ファイル`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - 再依頼は`prompt`で送り、初回の入力を再掲しない。

<!-- input-contract:bulk-replace-review:end -->

- `差分ファイル`: 置換した範囲の`git diff --word-diff=plain --word-diff-regex=.`をmanaged-temp内へ保存したファイルの絶対パス。

## 起動

`agents_server`の`start`を、`cwd`に置換した作業ツリー、`subagent_md_path`に`bulk-replace-review`、`extra_params`に`差分ファイル`だけを渡して1件呼ぶ。

## 受領

1. 返却の`読んだ変更箇所数`を、差分ファイルの変更を含む行数（`grep -c -F -e '[-' -e '{+' <差分ファイル>`）と比べる。
   少なければ報告済みの結果を保ち、未読の範囲（特定できなければ全差分）だけを新しい起動へ渡す。
   多ければ同じ担当へ数え直しを1回求めて比べ直す。
2. 指摘の採否の前にbugfixで期待と原因を確かめる（類似見直しの走査を独立した担当へ渡す時は役割`similar-review`を起動する）。
3. 指摘された文と置換候補に合わない文を、「表記の一括置換」手順5で書き直す。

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

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:bulk-replace-review:end -->

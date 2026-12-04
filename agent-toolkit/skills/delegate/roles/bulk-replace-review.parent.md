# 表記の一括置換と一括置換後レビュー担当の起動

```text
起動対象: bulk-replace-review.subagent.md
```

この文書は、表記の一括置換を適用した担当が、一括置換後レビュー担当を起動する前に読み、差分の渡し方と返却の検収を定める。
置換で意味を変えた箇所が残らないよう、全差分を独立した担当へ渡して検収する。

置換・書き直し・検査の手順は、`agent-basics:writing-standards/references/notation-rules.md`の「表記の一括置換」にある。
置換を始める前と、受領後に文を書き直す前に読む。
置換候補の選び方と書き直しの手順5がそこにあり、本書は起動と受領だけを扱うため。

## 運用条件

- 指摘の採否と修正の前に、bugfixで期待と原因を確かめる。
- 害が大きく、bugfixの類似見直しの走査を独立した担当へ渡す時は、役割`similar-review`の担当を起動する。
  結果の採否は委譲元が確定する。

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

- `差分ファイル`: 置換した範囲の`git diff --word-diff=plain --word-diff-regex=.`を、managed-tempの中のファイルへ保存した絶対パス。

## 起動

1. 本書「入力」の差分ファイルを保存し、`agents_server`の`start`を次の値で呼んで1件起動する。
   `cwd`は置換した作業ツリーの絶対パス、`subagent_md_path`は`bulk-replace-review`、`extra_params`は`差分ファイル`だけとする。

## 受領

1. 結果はdelegateの待機の手順で受け取る。
2. 全範囲を読んだことを確かめるため、返却の`読んだ変更箇所数`を、起動時に保存した差分ファイルの変更を含む行数（`読んだ変更箇所数`と同じ数え方。`grep -c -F -e '[-' -e '{+' <差分ファイル>`の値）と比べる。
   - 少ない場合は完了とせず、問題が報告された箇所の結果を保つ。
     返却のファイルと行から未読の範囲を特定し、その範囲だけを差分ファイルへ保存して新しい起動へ渡す。
     特定できなければ全差分を渡す。
   - 多い場合も完了とせず、数え方の不一致として同じ担当へ数え直しを1回求め、再び比べる。
3. 問題が報告された文と置換候補に合わない文を、「表記の一括置換」の手順5に従って書き直す。

<!-- return-contract:bulk-replace-review:start -->
<!-- 生成元: skills/delegate/roles/bulk-replace-review.subagent.md「出力」。手動編集しない。 -->
## 一括置換後レビューの返却契約

次の固定形式のみを返却する。
`未解決の指摘数`には、問題が見つかった箇所の件数を指定する。
`読んだ変更箇所数`は、差分中に`[-…-]`または`{+…+}`を含む行数で数える。

```text
状態: completed
未解決の指摘数: <0以上の整数>
読んだ変更箇所数: <件数>
<問題のある箇所ごとのファイルと行、観点、問題点、修正案。0件なら全件で問題が無いこと>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:bulk-replace-review:end -->

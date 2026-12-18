# 表記の一括置換と一括置換後レビュー担当の起動

```text
起動対象: bulk-replace-review.subagent.md
```

表記の一括置換で文の意味や期待値が壊れた箇所を成果物に残さないため、全差分を独立した一括置換後レビュー担当へ検収させる。
置換と書き直しの前は`agent-basics:writing-standards/references/text-checks.md`「表記の一括置換」を読む。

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

- `差分ファイル`: 置換範囲の`git diff --word-diff=plain --word-diff-regex=.`をmanaged-tempへ保存した絶対パス。

## 起動

`agents_server`の`start`へ、`cwd`に置換した作業ツリー、`subagent_md_path`に`bulk-replace-review`、`extra_params`に`差分ファイル`を渡して起動する。

## 受領

1. 見落としを防ぐため返却の`読んだ変更箇所数`を差分ファイルの変更行数（`grep -c -F -e '[-' -e '{+' <差分ファイル>`）と比べ、少なければ未読範囲（不明なら全差分）を新起動へ渡し、多ければ同じ担当へ1回数え直しを求める。
2. 指摘の採否前に`agent-basics:bugfix`で期待と原因を確かめ（類似走査を分担するなら`similar-review`を起動）、意味が変わった文と置換に馴染まない文を書き直す。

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

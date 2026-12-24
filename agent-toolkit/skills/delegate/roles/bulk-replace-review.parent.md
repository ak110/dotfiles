# 表記の一括置換と一括置換後レビュー担当の起動

```text
起動対象: bulk-replace-review.subagent.md
```

一括置換による意味変質や期待値破壊を防ぐため、`git diff --word-diff=plain --word-diff-regex=.`の保存ファイルを独立担当へ渡して全変更箇所を検収させる。

## 入力

<!-- input-contract:bulk-replace-review:start -->
<!-- 生成元: skills/delegate/roles/bulk-replace-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `差分ファイル`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:bulk-replace-review:end -->

## 起動

`agents_server`の`start`で`subagent_md_path`に`bulk-replace-review`を指定して起動する。

## 起動と受領

`agents_server.start`（`subagent_md_path: "bulk-replace-review"`）へ`差分ファイル`を渡して起動し、返却の`読んだ変更箇所数`が、差分中の`[-…-]`か`{+…+}`を含む行数と一致することを確かめて問題箇所を修正する。

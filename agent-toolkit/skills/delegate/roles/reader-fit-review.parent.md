# 読者別探索担当の起動と受領

```text
起動対象: reader-fit-review.subagent.md
```

文章の不明瞭さを想定読者の視点で確かめる`独立コンテキストレビュー`の役割`reader-fit-review`の起動契約を示す（作成者自身は`direct`確認の主体にならない）。

## 入力

<!-- input-contract:reader-fit-review:start -->
<!-- 生成元: skills/delegate/roles/reader-fit-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `成果物`、`種別`、`読者像`、`修正範囲`
- 任意入力名: `レビュー種別`、`未解決事項`、`比較資料`

- 定型の継続指示（`atk agents send-message`）:
  - `対象を更新して再レビューせよ`
    - 必須: なし
    - 任意: `成果物`、`比較資料`、`修正範囲`、`未解決事項`、`レビュー種別`

- `成果物`: 文書の絶対パス（複数はJSON配列か改行区切り）
- `比較資料`: 比べる2つのコミットのハッシュ（`<比較元>..<対象>`。サーバーが差分と両方の本文をそろえる）か、差分・比較元のファイルの絶対パス
- `修正範囲`: 変えた箇所と、影響を見てほしい範囲
- `種別`: `エージェント向け文書`か`人が読む文書`のどちらか（文書の内訳は`読者像`へ書く）

<!-- input-contract:reader-fit-review:end -->

## 起動

起動の要否・1回の量・`再レビュー`の条件は`agent-toolkit:exec-review/references/reviewer.md`「読者別探索」に従う。
`atk agents start --role reader-fit-review`で起動し、読者像ごとにまとめる。
先行の`独立コンテキストレビュー`は比較元・対象・差分・判定範囲・読者要件が同じで未解決0件の組だけ引き継ぐ。
`再レビュー`は同じ担当へ`atk agents send-message`の`--instruction '対象を更新して再レビューせよ'`を送り、変えた入力だけを`--param`で渡す（`成果物`を省くと、前回と同じ文書の今の本文を読む）。

## 受領

全入力成果物の個別判定と`未解決の指摘数`の一致を確認し、`agent-toolkit:exec-review/references/reviewer.md`「読者別探索」が採ると定める指摘を採否記録して`実行レビュー`等の`読者別探索:`欄へ申告する。
「分からない」「不安」という評価を画面の文の追加で直す前に、`agent-basics:ui-ux-standards/SKILL.md`「作成時の判断」の2を当てる。

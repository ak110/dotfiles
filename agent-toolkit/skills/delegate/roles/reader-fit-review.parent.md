# 読者別探索担当の起動と受領

```text
起動対象: reader-fit-review.subagent.md
```

作成者が前提知識で補ってしまう文章の不明瞭さを、想定読者の視点で独立点検する役割`reader-fit-review`の起動契約を示す（作成者自身は`direct`確認の主体にならない）。

## 入力

<!-- input-contract:reader-fit-review:start -->
<!-- 生成元: skills/delegate/roles/reader-fit-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `成果物`、`種別`、`読者像`、`修正範囲`
- 任意入力名: `レビュー種別`、`未解決事項`、`比較資料`

- 定型の継続指示（`send_message`）:
  - `対象を更新して再レビューせよ`
    - 必須: `成果物`
    - 任意: `比較資料`、`修正範囲`、`未解決事項`、`レビュー種別`

<!-- input-contract:reader-fit-review:end -->

## 起動

`agents_server`の`start`で`subagent_md_path`に`reader-fit-review`を指定して起動する。

`atk run-script agent-doc-changes -- --repo <対象worktree> <開始時点> <レビューHEAD> --review-risk`等で対象を確認する。
低リスク対象以外は同じ読者像ごとに`subagent_md_path`に`reader-fit-review`を指定して起動し、再レビューは`instruction: 対象を更新して再レビューせよ`を送る。

## 受領

全入力成果物の個別判定と`未解決の指摘数`の一致を確認し、`agent-basics:review-standards`に従って実害のある読解阻害を採否記録して実行レビュー等の`読者別探索:`欄へ申告する。

<!-- return-contract:reader-fit-review:start -->
<!-- 生成元: skills/delegate/roles/reader-fit-review.subagent.md「出力」。手動編集しない。 -->
## 読者別探索の返却契約

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従い、以下の形式のみを返す。
「未解決の指摘数」は本文に列挙した指摘の項目数と同じ値とし（複数成果物にまたがる同一指摘は全箇所を示して1件と数え、範囲外の仕様変更提案等は「新しい要件」へ分けて数えない）、「対象別の判定と証拠」には全入力成果物を同じ絶対パスで1回ずつ記載する。

```text
状態: completed
未解決の指摘数: <0以上の整数>
対象別の判定と証拠:
- 成果物: <絶対パス>
  完了状態: <completed|blocked>
  比較資料: <対象に対応する比較元・現行本文・差分・判定範囲>
  判定: <指摘の有無と該当する指摘の項目番号、または空範囲>
  根拠: <判定の根拠>
新しい要件: <要求の原文・割当先・範囲の判断への異論などの根拠付き記述。該当なしは「なし」>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
<番号付きの指摘ごとの、該当する全ファイルと箇所（行または見出し）、観点、問題点、修正案、根拠とした作成規範の所在（文書と節）、読者像が誤る判断・操作・検証>
<再レビューでは各指摘の分類と、初回レビューの不足を別項目にした記述>
<指摘が無い観点ごとの「指摘なし」>
```

再レビューは`agent-basics:review-standards`「再レビューの要否」で判定し、複数行の値は3文字以上字下げか先頭2空白の` - `で続ける。
外部前提不足の対象は`blocked`と続行不能2行にして他対象の判定を保ち、全対象`completed`のときだけ先頭に全体の`状態: completed`を置く。
<!-- return-contract:reader-fit-review:end -->

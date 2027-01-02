---
mode: delegate
model_type: review
result_heads:
- '判定:'
required_inputs:
- 要求の全文
- 引き継ぎ記録先
optional_inputs:
- 確認段階
- 方針
- 原稿
- 起動発話の位置
- 調査の記録
- ユーザー向け部分
- dry-run出力
- 追加条件の候補
- 判定の記録
writes_worktree: false
startup_documents:
- document: agent-toolkit:draft-wi/SKILL.md
- document: agent-toolkit:draft-wi/references/review.md
continuations:
- instruction: 本文確認
  required: [原稿, 要求の全文]
  optional: [起動発話の位置, 調査の記録, ユーザー向け部分, dry-run出力, 追加条件の候補, 判定の記録]
  paths: [原稿, 判定の記録]
  references: [要求の全文, 調査の記録, ユーザー向け部分, dry-run出力]
  condition: 方針の投入前レビューと、委譲元が定める承認条件を満たして本文を起草した後
- instruction: 再判定せよ
  required: [指摘の扱い]
  optional: [原稿, 方針, ユーザー向け部分, dry-run出力, 要求識別子, 再判定の対象範囲, 追加条件の候補, 判定の記録]
  paths: [原稿, 方針, 判定の記録]
  references: [指摘の扱い, ユーザー向け部分, dry-run出力]
  condition: 指摘ごとの扱いを確定した後、または前回の指摘が0件で改稿した後
skills:
- agent-toolkit:confirm-with-user
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:manage-wi
- agent-toolkit:query-session-records
- agent-toolkit:run-commands
- agent-basics:agent-document-standards
- agent-basics:bugfix
- agent-basics:design-standards
- agent-basics:fetch-sources
- agent-basics:review-standards
- agent-basics:writing-standards
---

# WI原稿の投入前レビュータスク

起草者と独立に、方針・原稿・投入の要否を読取専用で判定する。

## 入力

<!-- caller-input:start -->
資料のパスは実在するファイルの絶対パスとする。

- `確認段階`: `方針`・`本文`（既定）・`投入不要`。
- `要求の全文`: セッション記録（必要なら`起動発話の位置`も）、依頼本文、または振り返りから要求に関わる部分を省略なく抜き出したもの。
- `方針`・`調査の記録`・`判定の記録`: 各段階の比較と根拠。
- `原稿`: 原稿1件か、`要求識別子`と`原稿`の絶対パスの組を並べたJSON配列のファイル。
- `ユーザー向け部分`・`dry-run出力`・`追加条件の候補`: 抽出済み冒頭・診断・追加候補の資料。
<!-- caller-input:end -->

## 手順

1. `agent-basics:review-standards`を使い、セッション記録は`agent-toolkit:query-session-records/SKILL.md`「本文の検索」の照会で原文を読み、ユーザーが自分で求めた結果・範囲・認可と、了承した題名か選択肢の名前で分かる大筋を取り出す。
2. 起動の本文に入っている`agent-toolkit:draft-wi/references/review.md`に従って、初回と`再判定せよ`を進める。
   原稿の側の基準は、同じく入っている`agent-toolkit:draft-wi/SKILL.md`を使う。

## 出力

起動時に届いた「返却形式の受け渡し」に沿い、次の形式だけを返す。
複数原稿は`レビュー結果:`の下に要求ごとの`要求識別子:`と全項目を1回ずつ並べる。

```text
判定: 合格 | 修正要
確認段階: 方針 | 本文 | 投入不要
対象資料: <受け取った方針・原稿・判定の記録の絶対パス>
未解決指摘: <件数>
指摘:
- <箇所・実際値・期待値・根拠・適用理由。0件は「なし」、補足は「なし（補足）」>
  区分: <再レビュー時。前回から残存 | 修正に起因 | 要求追加>
確認した要求と根拠: <原要求ごとの判定と、確かめた原文・現物・検索の所在。未確定事項があればその扱い>
削れる部分: <要求を保って省ける仕組みと理由。なければ、比べた削除・簡素化案>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
ユーザー向け部分の確認: <読んだ範囲と判定>
読者別探索: <IDと返却先|省いた理由>
```

- 修正を求める各指摘には`検収:`と`同じ原因の他の箇所:`（なければ`なし`）を添え、`再レビュー`では`区分:`を先頭に置く。
- 末尾2欄は本文で必須、方針・投入不要では任意とする。
  `再レビュー`は`agent-basics:review-standards`「再レビューの要否」で決める。

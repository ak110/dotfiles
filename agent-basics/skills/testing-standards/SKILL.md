---
name: testing-standards
user-invocable: false
description: >
  テストコードを書く・直す・レビューする時、検証の手法と網羅範囲を設計・変更・レビューする時、
  分岐や判定の条件を変える時、画面の探索的な試行や状態遷移・並行処理・認可の検証の要否を決める時に使う。
  Playwright（`@playwright/test`、Pythonの`playwright`）を使う時も使う。
---

# テストの基準

このスキルは、テストで保証する契約と期待値を決め、変更が要求を満たすことを実装の変更で偽の失敗を出さない試験で確かめるための基準を示す。
試験を足す前の価値の判断、検証単位の選び方、失敗したテストの扱いも持つ。

## 条件付きで読む資料

次の条件が成り立ったら、判断や操作の前にその資料の全文を読む。

- テストコードを書く・レビューする時、検証の手法と網羅範囲を設計・変更・レビューする時、分岐や判定の条件を変える時は、`agent-basics:testing-standards/references/testing.md` を読む。
  同じ場面では `agent-basics:testing-standards/references/testing-design.md` もあわせて読む。
  画面の探索的な試行の要否と、状態遷移・並行処理・認可の検証を決める時も同じである。
  `agent-basics:testing-standards/references/testing.md` は試験を書く前の確認、分岐条件の裏付け、失敗と不安定の扱いを、`agent-basics:testing-standards/references/testing-design.md` は検証単位の選定、期待値の出所、試験の削除・統合を持ち、片方だけでは判断がそろわないため。
- `@playwright/test`・`playwright`（Playwright Test v1系とPythonバインディング）を使うテストを書く・直す時は、`agent-basics:testing-standards/references/playwright.md` も読む。

テストを実行して合否を判定する手順はcheck-execution、失敗の原因を調べる手順はbugfixが持つ。

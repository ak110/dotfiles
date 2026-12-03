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

- テストを新設・変更・レビューする時、分岐条件の裏付けや、試験の失敗・不安定さへの対処を決める時は、`agent-basics:testing-standards/references/testing.md`を読む。
- 検証単位や期待値を選ぶ時、試験の削除・置換・統合を判断する時、画面の探索的な試行の要否を決める時は、`agent-basics:testing-standards/references/testing-design.md`を読む。
  状態遷移・並行処理・認可の検証の要否を決める時も`agent-basics:testing-standards/references/testing-design.md`を読む。
  状態遷移の性質を確かめる条件や、試験による裏付けを決める時は`agent-basics:testing-standards/references/testing.md`も読む。
- `@playwright/test`・`playwright`（Playwright Test v1系とPythonバインディング）を使うテストを書く・直す時は、`agent-basics:testing-standards/references/playwright.md` も読む。

テストを実行して合否を判定する手順はcheck-execution、失敗の原因を調べる手順はbugfixが持つ。

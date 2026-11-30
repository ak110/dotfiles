---
name: ui-ux-standards
user-invocable: false
description: >
  エンドユーザーが操作する画面（Web以外を含む）を新設・変更・計画・レビューする時、実描画で確かめる時、
  HTML・CSS・クライアント側JavaScriptで画面や単体HTMLを作る時、検索・一覧の方式や表示を切り替える境界値を決める時、
  Web性能を改善する時、ロゴを制作・改訂・レビューする時に使う。
---

# 画面の基準

このスキルは、エンドユーザーが目的を迷わず達成できる画面を設計し、実描画で確かめるための基準を示す。
Web画面の実装の規則、アクセシビリティと性能、ロゴの品質の基準も持つ。

## 条件付きで読む資料

次の条件が成り立ったら、判断や操作の前にその資料の全文を読む。

- エンドユーザーが操作する画面（Web以外を含む）を新設・変更する時、その計画・作業項目を起草する時、実描画で確かめる時、ユーザビリティをレビューする時は、`agent-basics:ui-ux-standards/references/ui-ux.md` を読む。
  同じ場面では `agent-basics:ui-ux-standards/references/ui-ux-topics.md` もあわせて読む。
  `agent-basics:ui-ux-standards/references/ui-ux.md` は画面の目的から構成を決める基準を持つため。
  `agent-basics:ui-ux-standards/references/ui-ux-topics.md` は主題別の設計、アクセシビリティ、完了前の確認を持つため。
- 検索・一覧の方式（一致の方式、索引、ページ送り、総件数、並び替え）を設計・変更する時と、値に応じて色・状態・通知を切り替える境界値を決める時も、`agent-basics:ui-ux-standards/references/ui-ux.md` を読む。
  同じ場面では `agent-basics:ui-ux-standards/references/ui-ux-topics.md` もあわせて読む。
  画面を伴わない一覧取得のAPIも含む。
- エンドユーザー向けの画面をHTML、CSS、クライアント側JavaScriptで実装・変更・レビューする時は、`agent-basics:ui-ux-standards/references/ui-ux-web-rules.md` を読む。
  ユーザーへ単体で渡すHTML（レポート、ダッシュボード、可視化など）を作る・直す時も、同じ資料を読む。
- Web性能を改善・設計・レビューする時は、`agent-basics:ui-ux-standards/references/ui-ux.md` と `agent-basics:ui-ux-standards/references/ui-ux-topics.md` を読む。
  同じ場面では `agent-basics:ui-ux-standards/references/ui-ux-web-rules.md` もあわせて読み、3つとも使う。
  測定の条件と改善候補が別々の資料にあるため。
- ロゴ、ワードマーク、ブランドマークとそのアイコン展開を制作・改訂・レビューする時（その計画・作業項目の起草を含む）は、`agent-basics:ui-ux-standards/references/logo-quality.md` を読む。

機能とデータの正しさを確かめる試験はtesting-standards、公開サービスの法令上の義務はdesign-standardsが扱う。

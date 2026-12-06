---
name: agent-document-standards
user-invocable: false
description: >
  エージェント向け文書（AGENTS.md、CLAUDE.md、rules、スキル、サブエージェント定義、役割文書、委譲の依頼文）と
  hookを作る・改める・レビューする時と、その変更をWIや計画に起草する時に使う。
  規範の置き場所や既存の規範で対応済みかを判定する時、規範の記述量を点検・削減する時、
  ホスト機能の可否・入出力契約を調べる時、遮断・警告・通知を置くかを決める時も使う。
---

# エージェント向け文書の基準

このスキルは、エージェントがユーザーの要求に沿った判断を必要な時点で行えるように、エージェント向け文書とhookを書くための基準を示す。
規範の置き場所、追記と削減の判定、スキル・役割文書・hookそれぞれの書き方を持つ。
文章としての基準はwriting-standardsも合わせて使う。

## 書き始める

ここでのエージェント向け文書は、`AGENTS.md`、`CLAUDE.md`、ルール、`SKILL.md`、サブエージェント定義、references、役割文書などである。
これらを新設・編集・レビューする前と、その変更をWI・計画に起草する時は、`agent-basics:agent-document-standards/references/agent-documents-basics.md` を読む。
冒頭の目的、規範の構成、置き場所、条件と範囲の書き方がそこにあり、どの種類の文書にも要るため。

## 条件付きで読む資料

次の条件が成り立ったら、判断や操作の前にその資料の全文を読む。

- 規範を追記・新設・移動する置き場所を決める時は、`agent-basics:agent-document-standards/references/agent-documents-basics.md` の「置き場所と配送」と「定義の所有者」を使う。
  既存の規範・基準・手順で対応済み（被覆済み）かを判定する時も、同じ2節を使う。
  作業項目の起草・計画・レビュー・再発防止策の採否で判定する時も含む。
- 規範の不足や誤適用に対処して規定を足す・改める時と、文書の記述量を点検・削減する時は、`agent-basics:agent-document-standards/references/agent-documents-additions.md` を読む。
  規範の追記を含む変更要求・作業項目・計画の起草、その採否とレビューも含む。
  追記してよい条件と、削除・統合の根拠がそこにあるため。
- スキル（`SKILL.md`、frontmatter、references）を新設・編集する時は、`agent-basics:agent-document-standards/references/agent-skills.md` を読む。
  実行する行動・適用条件・例外・停止と再開は、その場で起動する`SKILL.md`本文に書く。
  条件付きでも資料だけへ置かない。
  資料に残すのは背景・仕様・対応表・例・測定結果である。
  資料を情報として読むだけで必要な判断と操作を選べるかを確認する。
  独立した長い手順は適用時に起動する別スキルへ分け、重複を削って既存の文書量の上限に収める。
- サブエージェント定義、委譲元の契約文書、委譲先の手順書を新設・編集する時と、サブエージェントが関わる手順を作る・改める時は、`agent-basics:agent-document-standards/references/sub-agents.md` を読む。
- hookスクリプトを新設・変更する時は、`agent-basics:agent-document-standards/references/claude-hooks.md` を読む。
  入出力、matcher、環境変数、出力フィールド、`PermissionRequest`・`UserPromptSubmit`・`Stop`・`SubagentStop`、Codexとの差、管理環境での実行の決まりがそこにあるため。
  ホスト機能の可否・入出力契約を調べる時、スキル編集で公式資料を確かめる時、子のClaude Codeへ環境変数を渡す時、モデルの更新で指示文を点検する時、auto modeのカスタムルールを書く・直す時も読む。
- hook・検査・CLIの判定で遮断・警告・通知を置くか、どれにするかを決める時と、遮断・警告を返すhookの判定を新設・変更する時は、`agent-basics:agent-document-standards/references/claude-hooks-block-warn.md` を読む。
  hookなどの生成元がエージェントへ直接渡す通知本文・`fix`・次の操作・言語・標識・圧縮時に会話へ入れる本文を新設・変更・レビューする時も読み、文面はwriting-standardsの「プログラムの出力メッセージ」にも従う。

設計の判断（構成要素や処理を止める判定を足すか）はdesign-standards、機械チェックスクリプトの作りはcoding-standardsが持つ。

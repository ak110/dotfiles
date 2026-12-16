---
name: agent-toolkit-conventions
user-invocable: false
description: >
  agent-toolkit・agent-basicsの配布時の採番・生成物同期・worktree検証、
  hookの実装・登録・判定・通知・出力、およびサブエージェント定義と役割文書の宣言・入出力契約を編集・レビューするときに使う。
---

# agent-toolkitの配布・hook・役割文書の規約

このスキルは、`agent-toolkit-edit`から分割した配布・hook・役割文書の規約を保持する。
プラグイン編集全体の入口は`.claude/skills/agent-toolkit-edit/SKILL.md`にある。

## 収録する資料

- 配布時の採番、生成物の同期、導入後の版の確認、worktreeでの編集時の注意: `.claude/skills/agent-toolkit-conventions/references/distribution.md`
- hookの実装・登録・判定・通知・出力の規約: `.claude/skills/agent-toolkit-conventions/references/hooks.md`
- サブエージェント定義と役割文書の宣言・接続・入出力契約: `.claude/skills/agent-toolkit-conventions/references/roles.md`

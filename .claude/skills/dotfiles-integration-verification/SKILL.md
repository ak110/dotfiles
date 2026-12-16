---
name: dotfiles-integration-verification
user-invocable: false
description: >
  dotfilesの統合準備での行数検査、レーン統合の最終検証と合成直後の短い検査、
  および公開前の検証・push前チェック・CI試験の初回結果確認を行うときに使う。
---

# dotfilesの統合・公開検証手順

このスキルは、`develop-dotfiles`から分割した統合準備・統合・公開前・push前・CI確認の検証手順を保持する。
開発環境準備・テスト配置・通常の検証実行は`.claude/skills/develop-dotfiles/SKILL.md`にある。

## 収録する資料

- 統合準備での行数検査、統合の最終検証、合成直後の短い検査: `.claude/skills/dotfiles-integration-verification/references/verification-integration.md`
- 公開前の検証、push前のチェックとCIだけが実行するチェック、CI試験の初回結果確認: `.claude/skills/dotfiles-integration-verification/references/verification-publishing.md`

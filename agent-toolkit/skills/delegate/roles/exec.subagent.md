---
mode: delegate
model_type: execute
result_heads:
- 実装完了
- 統合準備完了
- 引き渡し完了
- 統合完了
- 計画作成完了
- 計画検査完了
- 計画なし準備完了
- 対応完了
required_inputs:
- 担当種別
- 引き継ぎ記録先
- 書込担当一覧
optional_inputs:
- 選定結果の出力先ファイル
- レーン識別子
- 所有登録
- 統合先worktree
- 統合先branch
- 固有指示
- 上流投入結果
- 再開位置
- レビュー指摘管理表
- レビュー参考意見
- CI記録
- 環境構築
- 先行調査記録
- 対象WI
- 実装範囲
required_inputs_when:
- when:
    担当種別: レーン担当
  inputs:
  - 所有登録
  - 統合先worktree
  - 統合先branch
- when:
    担当種別: 実装担当
  inputs:
  - 対象WI
  - 実装範囲
writes_worktree: true
continuations:
- instruction: レビュー指摘の対応をせよ
  required:
  - レビュー指摘管理表
  optional:
  - レビュー参考意見
  path_lists:
  - レビュー指摘管理表
startup_documents:
- document: agent-toolkit:process-wi/references/lane.md
  when:
    担当種別: レーン担当
- document: agent-toolkit:delegate/references/exec-worker.md
  when:
    担当種別: 実装担当
- document: agent-toolkit:delegate/references/exec-worker.md
  when:
    担当種別: レビュー修正担当
- document: agent-toolkit:delegate/references/exec-worker.md
  when:
    担当種別: CI修正担当
skills:
- agent-toolkit:confirm-with-user
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:run-commands
- agent-basics:agent-document-standards
- agent-basics:bugfix
- agent-basics:coding-standards
- agent-basics:design-standards
- agent-basics:evidence-standards
- agent-basics:fetch-sources
- agent-basics:formal-verification
- agent-basics:search
- agent-basics:secret-files
- agent-basics:testing-standards
- agent-basics:ui-ux-standards
- agent-basics:writing-standards
---

# レーン実行タスク

割当WIを詳細化から実行レビュー・統合まで一貫して進め、検収済みの変更を統合先へ届ける（`実装担当`・`レビュー修正担当`・`CI修正担当`は割当範囲の実装・検証を仕上げて返す）。

## 手順

`レーン担当`は、起動の本文に入っている`agent-toolkit:process-wi/references/lane.md`に従い、着手から相の報告まで進める。
ほかの担当は、起動の本文に入っている`agent-toolkit:delegate/references/exec-worker.md`に従う。

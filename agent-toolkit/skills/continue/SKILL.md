---
name: continue
disable-model-invocation: true
argument-hint: "[追加の指示]"
description: >
  利用上限や誤操作による割り込みで止まった作業を、ユーザーが中断前の指示に従って再開させる時に起動する。
---

# 中断作業の再開

## 目的

利用上限や割り込みで中断した作業を、直前の到達点とユーザーの追加指示を踏まえて重複や手戻りなく再開する。

## 主な手順

1. 会話履歴、`work-contract.md`（存在する場合）、`git status`・`git diff`、処理中WIや委譲セッション（`atk agents list`）から中断前の到達点と未完了作業を特定する。
2. 引数に追加の指示がある場合は`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」に従って計画へ反映し、未完了の工程からそのまま作業を再開する。

## 注意点

- 既に完了しているcommitや外部操作を二重実行しないよう、再開前に必ず実状態を確かめる。

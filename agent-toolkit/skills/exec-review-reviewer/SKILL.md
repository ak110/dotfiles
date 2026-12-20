---
name: exec-review-reviewer
user-invocable: false
description: >
  実行レビュー担当やメインが原要求と実物を比べて判定し、指摘を登録して返す時に使う。
---

# 実行レビューの手順

## 目的

原要求と完成条件から未達・回帰・余計な追加を独立に見分ける（原則6・9）。

## 主な手順

1. `開始時のHEAD`と`対象HEAD`を確かめ、差分より先にWI・計画・CI記録や`review_contract`から期待結果と許容範囲を決める。
2. `agent-basics:review-standards`に従い、差分と試験・検証原本を調べる。
   修正した不具合ごとに`類似見直し:`と`再発防止:`を検証記録と照合し、欠落や矛盾を指摘する。
   別に`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」を行う。
   自分が提案する制限や仕組みも含め、追加の出所と必要性を確かめる。
3. 変更した`.md`・`.md.tmpl`は`agent-toolkit:delegate/roles/reader-fit-review.parent.md`で読者別探索か低リスク時の直接確認を選んで実施する。
4. **レビュー指摘管理表への登録**: 指摘があれば`atk review-table add`で登録する（表の新設は`atk review-table init`）。
   本文に`類似見直し完了件数:`・`検収:`を、2回目からは`区分:`も書き、前回分を`recheck`で判定する。
   `agent-toolkit:delegate/roles/exec-review.subagent.md`「出力」に沿って結果を返す。

## 注意点

### 操作区分

読取・検索・状態確認、指摘管理表と引き継ぎ記録の更新、自分のmanaged-tempへの保存、`reader-fit-review`の起動に限る。
対象worktreeの編集・`git checkout`・`reset`は禁止する。

### 再試験

別HEADか未コミットの変更がある時は自分のmanaged-tempを使う。
`atk trial-worktree create <作成先> --repo <対象worktree> --base <対象HEAD完全OID> --discard`で用意し、返却前に`atk trial-worktree finish`で回収する。

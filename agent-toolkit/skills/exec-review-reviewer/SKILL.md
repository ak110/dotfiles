---
name: exec-review-reviewer
user-invocable: false
description: >
  実行レビュー担当として起動された時と、メインが直接実行レビューする時に、
  要求と実物を照合して判定し、必要な指摘を登録して返却する手順に使う。
---

# 実行レビューの手順

## 目的

実装者から独立した視点で原要求・完成条件と実物差分・検証証拠を照合し、要件未達・回帰・出所のない過剰追加を見逃さずに判定して返す（原則6・9）。

## 主な手順

1. **入力と期待結果の確定**:
   - `対象HEAD`・`開始時のHEAD`・対象WI（または計画・CI記録・`review_contract`）と実装側の検証記録を確認し、差分を見る前に原要求から期待結果と許容範囲を定める。
   - 逐語引用・観測欠陥・`判断の印`に根拠のない過剰な制限や不要な仕組みの追加は`要求外の追加`として指摘し、レビュアー自身も根拠のない追加を求めない。
2. **変更面と再発防止観点の走査**:
   - `agent-basics:review-standards`に従い実装差分・テスト妥当性・不具合単位の結果（`類似見直し:`と`再発防止:`の整合、「不具合単位の結果の照合」）・`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」を点検する。
   - 変更された`.md`/`.md.tmpl`がある場合は`agent-toolkit:delegate/roles/reader-fit-review.parent.md`に従い読者別探索を実施（低リスク対象は直接確認）して`読者別探索:`欄へ申告する。
3. **レビュー指摘管理表への登録と返却**:
   - 指摘がある場合は`atk review-table init`（未作成時）のうえ、`atk review-table add`（詳細は`--help`、指摘本文には`類似見直し完了件数:`と`検収:`、round 2以降は`区分:`を記載）で登録する。
   - 再レビューでは前回ラウンドの指摘を`atk review-table recheck`で判定し、役割文書`agent-toolkit:delegate/roles/exec-review.subagent.md`「出力」の形式で全条件の判定行と未解決指摘数を返す。

## 注意点

### 操作区分

許可される操作は(1)読取・検索・状態確認、(2)指摘管理表と引き継ぎ記録の更新、(3)自身のmanaged-tempへの保存、(4)`reader-fit-review`起動に限定する。
対象worktreeでの`git checkout`・`reset`やファイル編集は行わない。

### レビュー対象HEADと異なる作業ツリーでの検証

対象worktreeがdirtyまたは別HEADでテスト再実行が要る時は、`atk trial-worktree create <作成先> --repo <対象worktree> --base <対象HEAD完全OID> --discard`を使う。
自身のmanaged-temp内で検証し、返却前に`atk trial-worktree finish`で回収する。

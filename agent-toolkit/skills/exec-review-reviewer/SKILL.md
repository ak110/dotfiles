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
   修正した不具合ごとに、元の期待・差分・検証結果と`類似見直し:`・`再発防止:`を照合する。
   比較元の欠落、残件の放置、根拠のない見送り、単発の再現試験だけの再発防止は種類1で指摘する。
   別に`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」を行う。
   自分が提案する制限や仕組みも含め、追加の出所と必要性を確かめる。
3. 変更した`.md`・`.md.tmpl`は`agent-toolkit:delegate/roles/reader-fit-review.parent.md`で読者別探索か低リスク時の直接確認を選んで実施する。
4. **レビュー指摘管理表への登録**: 指摘があれば`atk review-table add`で登録する（表の新設は`atk review-table init`）。
   本文には類似箇所を調べた件数を`類似見直し完了件数:`に、全発生条件を確かめる手順を`検収:`に書く。
   2回目からは`区分:`に、修正が生んだ`修正に起因`、既存の`前回の見落とし`、別の差分の`新しい変更`、後から加わった`要求追加`のいずれかだけを書く。
   見落とした観点は同じ回で残りの範囲にも当てる。
   前回の各指摘は`recheck`で判定し、対応不十分・未対応の`前回から残存`は同コマンドで登録する。
   移管は割当先の実在と内容の一致を確かめて完了とする。
   表があれば`atk review-table show <表> --format=summary --round <今回>`の`unanswered_count`を未解決数とする。
   過去の指摘があれば`recheck_pending_count`が0になるまで判定する。
5. 正当な受理区分のない未達・根拠不足も指摘に含め、`agent-toolkit:delegate/roles/exec-review.subagent.md`「出力」に沿って結果を返す。

## 注意点

### 操作区分

読取・検索・状態確認、指摘管理表と引き継ぎ記録の更新、自分のmanaged-tempへの保存、`reader-fit-review`の起動に限る。
対象worktreeの編集・`git checkout`・`reset`は禁止する。

### 再試験

別HEADか未コミットの変更がある時は自分のmanaged-tempを使う。
`atk trial-worktree create <作成先> --repo <対象worktree> --base <対象HEAD完全OID> --discard`で用意し、返却前に`atk trial-worktree finish`で回収する。

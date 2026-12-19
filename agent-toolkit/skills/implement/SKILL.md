---
name: implement
argument-hint: "[入力]"
description: >
  対話で今の実装が要ると判断した時や、ユーザーが`/atk-mode implement [入力]`か`/implement`で名指しした時に、
  押さえたAWIを基準に隔離worktreeで実装・検証・実行レビューし、マージ用AWIにする。
  process-wiが`merge_branch`を持つマージ用AWIを取り込む時にも使う。
---

# 即時実装とマージ用AWIの投入

## 目的

この会話で結果が要る変更を、主作業ツリーを汚さない隔離worktreeで実装・検証・独立コンテキストの実行レビューまで完遂し、稼働中の`process-loop`へ安全に引き渡す（停止時は公開まで完遂する）。

## 主な手順

1. **基準AWIの確定と押さえ**:
   - `agent-toolkit:intake-request`で方針を事前確認し、`agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」に従い基準AWIを用意する。
     独立検収（`wi-draft-review`）を通したうえで`atk wi start-processing`（新規は`atk wi add --start-processing`）により完了まで押さえる。
   - 関連する複数未処理AWIをまとめる場合は代表AWIへ要件と逐語引用を統合し、元AWIに代表への`depends_on`を付ける。
2. **隔離worktreeでの実装・検証・commit**:
   - 最新のクリーンな統合済みコミットから隔離worktreeと作業ブランチを作成し、実装・変更範囲の検証・commitを行う。
   - 単一AWIの実装では処理対象WI一覧（計画ファイル）の作成を省き、AWI本文を基準にそのまま次工程へ進んでよい（複数WI統合時など必要な場合のみ`agent-toolkit:write-plan`を使う）。
3. **独立コンテキストの実行レビュー収束**:
   - `agent-toolkit:exec-review`に従い、実装者と別コンテキストのレビュー担当で未解決指摘0件まで収束させる（画面差分がある場合は`ui-ux-review`合格も通す）。
4. **一時ブランチpushとマージ用AWI引き渡し**:
   - 作業ブランチを`git push origin HEAD:refs/heads/<ブランチ名>`でpushし、CI通過を確認する。
   - 押さえたAWIへ`merge_branch: <ブランチ名>`と`## 実装と検証の結果（<OS観測の時差付き日時>）`を`atk wi edit <WI> --append --body-file <原稿>`で追記し、`atk wi verify-merge <WI> --head <完全OID>`を通す。
   - `process-loop`稼働中は`atk wi return-to-inbox`でキューへ戻して隔離worktreeを回収し、`process-loop`が停止して復旧不能な場合はそのまま主作業ツリーへの取り込みと`agent-toolkit:publish-changes`まで完遂する。

## 注意点

### マージ用AWIの処理

`process-wi`・`process-loop`（または巡回停止時のメイン）が`merge_branch`付きAWIを取り込む時は次を守る。

1. `merge_branch`が共有系統ブランチ（`main`・`master`・`develop`等）でないことを必ず確かめてから`git fetch origin <merge_branch>`と`atk wi verify-merge`を実行する。
2. ベースが祖先なら`--ff-only`で取り込み、分岐している場合は隔離worktreeでマージ・全体検証（競合解消commitが生じた場合は差分へ`exec-review`）を通す。
3. `atk wi adopt <WI> --commit <統合後OID>`で閉じ、ベースpush成功後に共有ブランチでないことを再確認して`git push --force-with-lease`でリモート一時ブランチを削除する。

### 中止と後始末

途中で中止する場合は未統合の押さえAWIを`atk wi return-to-inbox`へ戻し（新規起票のみで不要になったAWIは`atk wi rm`、ユーザー`hold`は維持）、隔離worktreeとローカル一時ブランチを回収する。

手動で取り込む前に`atk wi process-loop status`の全稼働先でオーケストレーターの停止か起動失敗の反復と他起動の不在を確かめる。
「応答なし」の場所は停止とみなさない。

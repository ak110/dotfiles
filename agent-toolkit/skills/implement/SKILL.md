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
   - `agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」に従い、必要な時だけ方針を事前確認する。
     `agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」に従い基準AWIを用意する。
     独立検収（`wi-draft-review`）を通したうえで`atk wi start-processing`（新規は`atk wi add --start-processing`）により完了まで押さえる。
   - 関連する複数未処理AWIをまとめる場合は代表AWIへ要件と逐語引用を統合し、元AWIに代表への`depends_on`を付ける。
2. **隔離worktreeでの実装・検証・commit**:
   - 最新のクリーンな統合済みコミットから隔離worktreeと作業ブランチを作成し、実装・変更範囲の検証・commitを行う。
   - 単一AWIの実装では処理対象WI一覧（計画ファイル）の作成を省き、AWI本文を基準にそのまま次工程へ進んでよい（複数WI統合時など必要な場合のみ`agent-toolkit:write-plan`を使う）。
3. **独立コンテキストの実行レビュー収束**:
   - `agent-toolkit:exec-review`に従い、実装者と別コンテキストのレビュー担当で未解決指摘0件まで収束させる（画面差分がある場合は`ui-ux-review`合格も通す）。
4. **一時ブランチpushとマージ用AWI引き渡し**:
   - ユーザーやプロジェクトがpushを禁じた時は公開せず、隔離worktreeを保ち、所在・完全OID・検証結果と未統合であることをAWIに残す。
   - 公開できる単発の実装は作業ブランチを`git push origin HEAD:refs/heads/<ブランチ名>`で送る。
     原稿先頭のfrontmatterに`merge_branch: <ブランチ名>`を書く。
     押さえたAWIの本文に`## 実装と検証の結果（<OS観測の時差付き日時>）`を`atk wi edit <WI> --append --body-file <原稿>`で追記する。
     送った完全OID、検証・レビュー結果、CIの状態と、失敗時は今回の変更の外に原因があるかの判断と根拠を残す。
   - 戻す前に`atk wi verify-merge <WI> --head <完全OID>`を実行する。
     CIの未完了・失敗だけなら非0でも戻せる。
     入力不正・ブランチ不在は直し、CI対象外で同等検証の記録を求められたら補って再検査する。
   - 常駐へ渡す時は`atk wi return-to-inbox`で戻して隔離worktreeを回収する。
     後続のCIは取り込み側が確かめるため、完了を待たずに会話を終えてよい。
     担当の常駐が停止して復旧不能で、取り込める場合はそのまま主作業ツリーへの取り込みと`agent-toolkit:publish-changes`まで完遂する。
     レーンをまとめて渡す時は単発と違い、`agent-toolkit:process-wi/references/integration.md`に従いCI成功を待つ。

## 注意点

### マージ用AWIの処理

`process-wi`・`process-loop`（または巡回停止時のメイン）が`merge_branch`付きAWIを取り込む時は次を守る。
手動で取り込む前に`atk config repos list`と`atk wi process-loop status`で公開担当と稼働を確かめる。
担当が未設定なら進む。
設定済みなら、会話からの起動では担当と同じ場所でも担当の常駐の停止を確認できた場合に限り進む（応答なしや照会先なしは停止ではない）。

1. 共有系統（ベース・デフォルト・`main`・`master`・`develop`・登録した系統）や`release/*`は取り込まない。
   同じ`merge_branch`の未終了WIを全て集め、`git fetch origin <merge_branch>`で得た先端の完全OIDで各WIに`atk wi verify-merge`を実行する。
   - 入力不正・ブランチ不在なら取り込まない。
     自動返却などで検証・レビュー結果やCI状態の記録がない、OIDが異なる、またはCI対象外で必要な同等検証の記録がない場合は、取り込む側で同じOIDの検証を終えるまで待つ。
   - 記録がそろえば、CI未完了だけでは止めない。
     失敗時は変更外の原因と判断した根拠を確かめ、変更に原因がある場合も、原因が未確定の場合も組ごと担当へ返す。
2. 組ごとに一度、ベースが祖先なら`--ff-only`で取り込み、分岐している場合は隔離worktreeでマージ・全体検証（競合解消commitが生じた場合は差分へ`exec-review`）を通す。
3. 組の全件を統合後のOIDでまとめて採用し、通常は公開後の`publish-candidate`にリモート一時ブランチの削除を任せる。
   会話で手動公開した時はベースへのpush成功後に共有系統でないことを再確認し、取得時と先端が同じ一時ブランチだけを削除する。
   `git push --force-with-lease=refs/heads/<ブランチ>:<取得時完全OID> origin :refs/heads/<ブランチ>`を使う。
   自分の隔離worktreeとローカル一時ブランチも、他の作業が使っていないことを確かめて回収する。

### 中止と後始末

途中で中止する場合は未統合の押さえAWIを`atk wi return-to-inbox`へ戻し（新規起票のみで不要になったAWIは`atk wi rm`、ユーザー`hold`は維持）、隔離worktreeとローカル一時ブランチを回収する。

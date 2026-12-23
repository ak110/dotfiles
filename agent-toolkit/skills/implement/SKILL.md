---
name: implement
argument-hint: "[入力]"
description: >
  対話で受けた変更のうち、通常のAWIの反映を待てない、この会話の残りの作業に要る、またはprocess-loopに任せられない場合や、
  ユーザーが`/atk-mode implement [入力]`か`/implement`で名指しした時に、
  自分の担当にしたAWI（`processing`）を基準に隔離worktreeで実装・検証・実行レビューし、マージ用AWIにする。
---

# 即時実装とマージ用AWIの投入

## 目的

`agent-toolkit:atk-mode/SKILL.md`「手段の選び方」でこのセッションでの実装を選んだ変更を、主作業ツリーを汚さない隔離worktreeで実装・検証・独立コンテキストの実行レビューまで完遂し、稼働中の`process-loop`へ安全に引き渡す（停止時は公開まで完遂する）。

## 主な手順

1. **基準AWIの確定と押さえ**:
   - `agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」に従い、必要な時だけ方針を事前確認する。
     `agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」に従い基準AWIを用意する。
     独立検収の要否は`agent-toolkit:draft-wi/SKILL.md`「直接起草と独立した検収の選択」で決め、`atk wi start-processing`（新規は`atk wi add --start-processing`）により完了まで押さえる。
   - 関連する複数未処理AWIをまとめる場合は代表AWIへ要件と逐語引用を統合し、元AWIに代表への`depends_on`を付ける。
2. **隔離worktreeでの実装・検証・commit**:
   - 最新のクリーンな統合済みコミットから隔離worktreeと作業ブランチを作成し、実装・変更範囲の検証・commitを行う。
   - 誤ると作り直しが大きい判断がある時と、常駐・定期の仕組みを足すか、動く数・場所・主体を変える時と、並行して動く処理・通知・画面の読み直しの順序か、その順序に依る試験を変える時は、実装の前に`agent-toolkit:implement/references/pre-check.md`の確認をする。
   - 単一AWIの実装では処理対象WI一覧（計画ファイル）の作成を省き、AWI本文を基準にそのまま次工程へ進んでよい（複数のWIをまとめて追跡する時だけ、`agent-toolkit:process-wi/references/lane.md`「複数のWIの一覧を作る時」に従って作る）。
3. **独立コンテキストの実行レビュー収束**:
   - `agent-toolkit:exec-review`に従い、実装者と別コンテキストのレビュー担当で収束させる（画面差分がある場合は`ui-ux-review`合格も通す）。
4. **一時ブランチpushとマージ用AWI引き渡し**:
   - ユーザーやプロジェクトがpushを禁じた時は公開せず、隔離worktreeを保ち、所在・完全OID・検証結果と未統合であることをAWIに残す。
   - 公開できる単発の実装は作業ブランチを`git push origin HEAD:refs/heads/<ブランチ名>`で送る。
     原稿先頭のfrontmatterに`merge_branch: <ブランチ名>`を書く。
     押さえたAWIの本文に`## 実装と検証の結果（<OS観測の時差付き日時>）`を`atk wi edit <WI> --append --body-file <原稿>`で追記する。
     送った完全OID、検証・レビュー結果、CIの状態と、失敗時は今回の変更の外に原因があるかの判断と根拠を残す。
   - 対象リポジトリの`pyproject.toml`に`[tool.agent-toolkit.merge-queue]`があれば、追記に`先端: <レビューを通した完全OID>`だけの行を足し、`atk wi return-to-inbox`で戻して隔離worktreeを回収する。
     列（マージキュー）の担当が検証して統合先へ入れるので、自分では取り込まず、`atk wi verify-merge`も要らない。
     先端の行がないか、枝の先端と違う変更は、理由を付けて戻される。
     以下は、列を使わないリポジトリの手順である。
   - 戻す前に`atk wi verify-merge <WI> --head <完全OID>`を実行する。
     CIの未完了・失敗だけなら非0でも戻せる。
     入力不正・ブランチ不在は直し、CI対象外で同等検証の記録を求められたら補って再検査する。
   - 常駐へ渡す時は`atk wi return-to-inbox`で戻して隔離worktreeを回収する。
     後続のCIは取り込み側が確かめるため、完了を待たずに会話を終えてよい。
     `agent-toolkit:process-wi/SKILL.md`「統合・公開を行える場所」で自分が統合・公開してよい場合は、常駐へ渡さず主作業ツリーへの取り込みと`agent-toolkit:publish-changes`まで完遂する。
     レーンをまとめて渡す時は単発と違い、`agent-toolkit:process-wi/references/lane.md`「公開担当へ渡す」に従いCI成功を待つ。

## 注意点

### 中止と後始末

途中で中止する場合は未統合の押さえAWIを`atk wi return-to-inbox`へ戻し（新規起票のみで不要になったAWIは`atk wi rm`、ユーザー`hold`は維持）、隔離worktreeとローカル一時ブランチを回収する。

---
name: implement
argument-hint: "[--uwi] [入力]"
description: >
  対話で受けた変更のうち、通常のAWIの反映を待てない、この会話の残りの作業に要る、またはprocess-loopに任せられない場合や、
  ユーザーが`/atk-mode implement [入力]`か`/implement`で名指しした時に、
  自分の担当にしたAWI（`processing`）を基準に隔離worktreeで実装・検証・実行レビューし、マージ用AWIにする。
---

# 即時実装とマージ用AWIの投入

## 目的

`agent-toolkit:atk-mode/SKILL.md`「手段の選び方」でこのセッションでの実装を選んだ変更を、隔離worktreeで実装・検証・`実行レビュー`まで終え、稼働中の`process-loop`へ引き渡す（停止時は公開まで完遂する）。

## 主な手順

1. **基準AWIの確定と着手**:
   - `agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」に従い、必要な時だけ`方針確認`をする。
     `agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」に従い基準AWIを用意する。
     `投入前レビュー`の要否は`agent-toolkit:draft-wi/SKILL.md`「直接起草と投入前レビューの選択」で決める。
     `atk wi start-processing`（新規は`atk wi add --source=implement --start-processing --from-wi <WI名かnone>`）により完了まで自分の担当にする。
   - 関連する複数未処理AWIをまとめる場合は代表AWIへ要件と逐語引用を統合し、元AWIに代表への`depends_on`を付ける。
2. **隔離worktreeでの実装・検証・コミット**:
   - 最新のクリーンな取り込み済みコミットから隔離worktreeと作業ブランチを作成し、実装・`変更範囲の検証`・コミットを行う。
   - 実装の前に、本書「実装前確認が要る時」に当たるかを見る。
     画面・コマンド・自動処理の今の動作を変えるのに、その動作を初めて入れた変更と理由（または「理由は不明」の記載）がAWIになければ、`agent-toolkit:draft-wi/SKILL.md`「今の動作になった理由の確認」も行う。
3. **実行レビューの収束**:
   - `agent-toolkit:exec-review`に従い、実装担当と別コンテキストのレビュー担当で収束させる（画面・通知の変更がある場合は、`agent-toolkit:delegate/roles/ui-ux-review.parent.md`に従って`ui-ux-review`合格も通す）。
4. **一時ブランチのプッシュとマージ用AWIの登録**:
   - ユーザーやプロジェクトがプッシュを禁じた時は公開せず、隔離worktreeを保ち、所在・完全OID・検証結果と未取り込みであることをAWIに残す。
   - 公開できる単発の実装は作業ブランチを`git push origin HEAD:refs/heads/<ブランチ名>`で送る。
     原稿先頭のfrontmatterに`merge_branch: <ブランチ名>`を書く。
     担当しているAWIの本文に`## 実装と検証の結果（<OS観測の時差付き日時>）`を`atk wi edit <WI> --append --body-file <原稿>`で追記する。
     指摘の表があれば、`atk review-records commit <表の絶対パス>`で保存する。
     送った完全OID、検証・レビュー結果、CIの状態（失敗時は今回の変更の外に原因があるかと根拠）を残す。
   - 対象リポジトリの`pyproject.toml`に`[tool.agent-toolkit.merge-queue]`があれば、追記に`先端: <レビューを通した完全OID>`だけの行を足す（行がないか、ブランチの先端と違うと戻される）。
     `atk wi return-to-inbox`でマージキューへ渡し、隔離worktreeを回収する。
     分岐の前に`agent-toolkit:process-wi/SKILL.md`「取り込み・公開を行える場所」で公開担当の場所と常駐の稼働を確かめる。
     公開担当の場所の常駐が動いていれば、取り込みはマージキュー担当に任せる。
     停止を確かめて自分が公開してよい時は、`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」に沿って、設定の`guide`に従うマージキュー担当を1人起動して取り込みと公開まで終える。
     以下は、マージキューを使わないリポジトリの手順である。
   - 戻す前に`atk wi verify-merge <WI> --head <完全OID>`を実行する。
     CIの未完了・失敗だけなら非0でも戻せる。
     入力不正・ブランチ不在は直し、CI対象外で同等検証の記録を求められたら補って実行し直す。
   - 常駐へ渡す時は`atk wi return-to-inbox`で戻して隔離worktreeを回収する。
     後続のCIは取り込み側が確かめるため、完了を待たずに会話を終えてよい。
     `agent-toolkit:process-wi/SKILL.md`「取り込み・公開を行える場所」で自分が取り込み・公開してよい場合は、常駐へ渡さず主作業ツリーへの取り込み、`agent-toolkit:publish-changes`の「ローカルの開発環境への反映」、公開まで完遂する。
     レーンをまとめて渡す時は`agent-toolkit:process-wi/references/lane.md`「取り込み」に従う。

### 実装前確認が要る時

<!-- references:pre-check-when:start -->
<!-- 生成元: agent-toolkit/skills/implement/references/pre-check.md「実装前確認が要る時」。手動編集しない。 -->
次のどれかに当たる時は、実装の前に`agent-toolkit:implement/references/pre-check.md`の`実装前確認`をする。

- 誤ると作り直しが大きい判断がある。
- 常駐・定期の仕組みを足すか、動く数・場所・主体を変える。
- 並行して動く処理・通知・画面の読み直しの順序か、その順序に依る試験を変える。

既存の仕組みを別の設計へ置き換えた時、仕組みを新設した時、2つ以上の手順や節をまとめて消した・移した・戻した時は、`実行レビュー`の前に`agent-toolkit:implement/references/pre-check.md`「切り替える前の洗い出し」もする。
<!-- references:pre-check-when:end -->

## 注意点

### `--uwi`で始めた時

入力の先頭に`--uwi`がある時は、ユーザーが端末を離れて`atk serve`から答えられるように、`方針確認`（端末で行う）の後の質問と完了報告を、1つのUWIに続けて書く。

1. 最初の質問か報告でUWIを作る（`atk wi add --type=uwi --from-wi <WI名かnone> --source=implement`）。
   その後は`atk wi reply <UWI>`で同じUWIに足す（ユーザーの投稿がある時は、`atk wi show`で読んだ最後の投稿のIDを`--post <ID>`で渡す）。
   質問は`--question-file`で1問ずつ渡し、前の問いが未回答なら、回答を受けてから次を足す（先に足すと、前の問いへの回答が承認として扱われない）。
   完了報告は、会話の文章で書き（`agent-toolkit:report-to-user`の見出しの書式は使わない）、`atk wi adopt <UWI> --reply-file <報告>`で最後の投稿として残して閉じる。
   ユーザーの投稿がある時だけ`--answer-dispositions <JSON>`も要り、`post`に最後の投稿のIDを書く。
   質問が1度もなかった時は、`atk wi add --type=uwi --from-wi <WI名かnone> --source=implement --question-type=report --notice=now --body-file <報告>`で作る。
   本文の1行目は`# 報告: <結果>`とする。
   閉じるのは読んだユーザーで、`adopt`しない。
   本文は`agent-toolkit:draft-wi/references/draft-uwi.md`「載せる情報」に従って書く。
2. 端末には、書いたUWIの名前だけを出す（完了報告の`send_to_user`も同じ）。
3. 質問を書いたら、待つ間にできる作業を進め、`atk wi wait --uwi <UWI> --timeout <秒>`を背景で実行して回答を受ける。
   時間切れなら同じ待機を続ける。
   回答を受けたら`atk wi show <UWI>`で読み、ほかの担当が先に処置しないように、初回は`atk wi start-processing <UWI>`で自分の担当にする（そのまま次の質問を足せる）。
   完了報告を書いてから会話を終える。

指定がない時は、質問と完了報告を端末で行い、UWIにするかも尋ねない。

### 中止と後始末

途中で中止する場合は未取り込みの担当AWIを`atk wi return-to-inbox`へ戻し（新規起票のみで不要になったAWIは`atk wi rm`、ユーザー`hold`は維持）、隔離worktreeとローカル一時ブランチを回収する。
`--uwi`で始めた時は、中止したことと理由を本書「`--uwi`で始めた時」の完了報告と同じ方法で知らせる。
UWIがあれば最後の投稿として閉じ、なければ同節の`atk wi add --type=uwi --from-wi <WI名かnone> --source=implement`に報告用の引数を付けて作る。

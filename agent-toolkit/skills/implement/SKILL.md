---
name: implement
argument-hint: "[入力]"
description: >
  対話で今の実装が要ると判断した時や、ユーザーが`/atk-mode implement [入力]`か`/implement`で名指しした時に、
  着手して押さえたAWIを基準に隔離worktreeで実装・検証・実行レビューし、マージ用AWIにする。
  process-wiがfrontmatterに`merge_branch`を持つマージ用AWIを取り込む時にも使う。
---

# 即時実装とマージ用AWIの投入

要求を着手して押さえたAWIとして確定し、隔離worktreeで実装・検証・独立コンテキストの実行レビューまで収束させてマージ用AWIにする手順を示す。
未起動なら先に`agent-toolkit:atk-mode`を起動し、責務境界は`agent-toolkit:atk-mode/SKILL.md`「入口ごとの役割」に従う。
案や方針提示のみの依頼は実装へ広げず事前確認までで答える（外部資料起点は報告前に`agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」の独立確認を通す）。
複数AWIを代表へ統合する詳細手順は`agent-toolkit:implement/references/awi-grouping.md`を読む。

稼働中の`process-loop`がある通常時は、主作業ツリーとの二重書込競合を防ぐためメインは一時ブランチpushとマージ用AWIのキュー返却までを担い、取り込みと公開は「マージ用AWIの処理」へ渡す。
反対に、稼働先の`atk wi process-loop status`でオーケストレーターが停止・起動失敗反復で他起動もないと確認できた場面では、放置を防ぐため同じ会話のメインが手動手順（`レーン: なし`、手順1〜5）を進める。
合わせて`agent-toolkit:publish-changes`で公開・CI検収・稼働反映まで完遂する。
途中でオーケストレーターが稼働開始した場合は競合防止のためマージ用AWI引き渡しへ切り替え、巡回再起動が要る場合は反映後に`agent-toolkit:intervene`で1回だけ行う。

## 手順

1. **組分けの自律決定**: `merge_branch`を持たない未処理（`inbox`とユーザー保留`hold`）のAWIを処理対象とする。
   組分けは`agent-toolkit:draft-wi/SKILL.md`「AWIの粒度と統合」の既定で自律決定する。
   妨げ解消の優先順は`agent-toolkit:process-loop/SKILL.md`「選定」に従い、既`merge_branch`項目は「マージ用AWIの処理」で個別に取り込み、実装は近い文脈の元担当の継続を優先する。
2. **基準AWIの用意と押さえ**: 認可範囲内でメインが組ごとに調査・起草・検収・保存を担う（環境制約で読めない場合は下書きと未検証範囲だけを返し完了扱いしない）。
   1. 現物調査前に`agent-toolkit:work-contract`を用意し、単独既存AWI（`inbox`）は並行取得を防ぐため`atk wi start-processing`で手順6/7まで押さえる。
      ユーザー保留`hold`は解かず保留のまま使い、複数統合組の元AWIは代表統合手順3まで変更せず、本作業着手分と`hold`分を区別記録する。
      合わせて`agent-toolkit:draft-wi/SKILL.md`「投入」「対象の調査基点」で宛先系統と完全OIDを固定する。
   2. `agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」で方針を確定して事前確認で組構成と理由を示し、組分け変化時は2.1からやり直す。
   3. 単独既存AWIは`agent-toolkit:write-plan/SKILL.md`「詳細化」で詳細化要否を判定して必要な原稿だけを起草する。
      複数統合組は`agent-toolkit:implement/references/awi-grouping.md`「元のAWIを代表に統合する」手順1〜2で代表原稿を起草する。
   4. 代表・新規・通常本文更新（および独立検収対象の詳細化）は`agent-toolkit:delegate/roles/wi-draft-review.parent.md`で独立検収を受ける。
      指摘と追加発話は`agent-toolkit:add-awi-by-user/SKILL.md`「指摘の分類と処置」と`agent-toolkit:draft-wi/SKILL.md`「投入」手順1で処置・再検収する。
   5. 保存直前に起動発話以降のユーザー発話原本を読み直して反映・送達を確かめる。
   6. 合格後に組ごと1回だけ保存・検収する（代表・新規は`atk wi add --start-processing`、単独更新は`atk wi edit`、詳細化は`atk wi edit --detail`を使う）。
      `merge_branch`未設定での誤選定を防ぐため手順6/7まで所有を保つ。
   7. 対象0件または中止時はpushせず「中止と後始末」で終える。
      代表待機中の元AWIは実装対象外とし、組分けを変える未回答確認や詳細化保存検収待ちの間は計画・実装委譲を始めず、基点変更時は`agent-toolkit:commit-changes`に従い新基点worktreeへ移して再検証する。
3. **隔離worktreeと作業ブランチ作成**: 主作業ツリーを変更せず、未検収レーンや未commit差分を除いた最新のクリーンな統合済みコミットをベースに選ぶ。
   上流取得後の宛先ベースまたは固定完全OID（より新しい統合先採用時は理由を追記）からプロジェクト命名規則のブランチと隔離worktreeを作って環境を整える。
4. **実装・変更範囲検証・commit**: 隔離worktreeで`agent-toolkit:process-wi/SKILL.md`「レーン担当の工程」2（手順2〜4・8）・3・4を`single-lane`同様に読み替えて実行する。
   `atk agents notify`往復は省いて`agent-toolkit:confirm-with-user`で直接確認し、後続分割AWIはメイン自身が起草保存する。
   - `agent-toolkit:verify-changes/SKILL.md`「統合実行ツール経由の起動」の共有検証枠と`agents_concurrency`を守って先行検証完了を待つ（試験時間上限は緩めず、方針変更時は`agent-toolkit:intake-request`手順7で扱う）。
   - 押さえたAWIを載せた処理対象WI一覧を`agent-toolkit:write-plan`で作り、手順7の資源回収前に`atk wi-processing-lists commit <一覧絶対パス>`で保存する（配布物バージョンは上げず更新種別と根拠をAWIへ記す）。
5. **独立コンテキストの実行レビュー収束**: レビュー基準`計画`・`WI`で計画と押さえたAWIを渡して実行レビューを収束させる。
   `agent-toolkit:delegate/roles/ui-ux-review.parent.md`「画面差分と既存判定の照合」で画面差分がある場合は同一成果へのUI/UXレビュー合格も受理してから次へ進む。
6. **一時ブランチのpush**: 一時ブランチ作成とpushは統合引き渡しの作業手段であるためユーザー確認なしにclean確認後`git push origin HEAD:refs/heads/<一時ブランチ名>`を実行し完全OIDを確かめる。
   - GitHubで検証workflow名が`CI`以外なら`merge_ci_workflow`を指定する。
     作業ブランチpushがCI対象外で同OID実行が未存在と確定した場合だけ`glab ci run`または`gh workflow run`で手動起動してOID一致を確かめる（一覧未反映だけの段階では重複起動せず、ローカル検証証拠はworktree外へ保存する）。
   - プロジェクト規範またはユーザー明示指定が作業ブランチpushを禁じる場合だけは無断公開を防ぐためpushせず、隔離worktreeを保って「実装結果の追記」で所在・完全OID・検証結果を追記して手順8へ進む。
     完成済みなら採用し、外部待ちや未統合判断待ちは`agent-toolkit:manage-wi`に従いUWI依存・再開条件保存確認後に本作業着手分だけ`return-to-inbox`する（代表採用時は元AWIを終了する）。
7. **マージ用AWI更新・キュー返却・一時資源回収**:
   - `merge_branch`なしでの誤選定を防ぐため押さえたままfrontmatterに`merge_branch: <ブランチ名>`と変更内容・検証結果・実行レビュー収束結果を「実装結果の追記」で保存する。
   - `atk wi verify-merge <ファイル名> --head <push済み完全OID>`でCI状態を確認して追記する。
     他セッション起因の共有ブランチ失敗時は状況確認して調整し、push CI対象外かつ取り込み先CI確定時は公開工程判定、未確定時は同OIDでの同等検証とレビュー結果を`merge_local_verification`付きで追記する。
   - 本文一致確認後に`atk wi return-to-inbox`で戻す（巡回停止例外では戻さず「マージ用AWIの処理」手順5まで進め、ユーザー`hold`は維持する）。
     他組が同worktreeを継続使用中でないことを確認してworktree・一時ディレクトリ・ローカル一時ブランチを回収する。
8. **完了報告**: `agent-toolkit:report-to-user`に従い報告する。

## 元のAWIを代表に統合する

複数AWIを代表AWIへ統合する手順と「旧代表への依存を外す」手順は、`agent-toolkit:implement/references/awi-grouping.md`を読んで適用する。

## 中止と後始末

中止や対象0件終了時は、`agent-toolkit:commit-changes`と手順7の保持条件に従い隔離worktree・一時ディレクトリ・ローカル一時ブランチを回収する。
リモート一時ブランチは他担当未引き渡し時のみ先端一致の条件付き削除を使い、不成立時は保持して所在を返す。
代表統合組の中止時は他担当着手・変更項目に触れず、`agent-toolkit:implement/references/awi-grouping.md`「旧代表への依存を外す」で依存解除を確認する。
その後に本作業押さえ分の元AWIを`return-to-inbox`、新規保存AWIと参照なしの旧代表を`atk wi rm`で整理する（ユーザー保留`hold`には触れない）。

## 実装結果の追記

`## 実装と検証の結果（<タイムゾーン付き日時、重複時は秒以下付き>）`見出しの原稿（マージ指定時のみ先頭frontmatter付き）を作り、既存`## 反映内容と反映先`を書き換えずに`atk wi edit <WI> --append --body-file <原稿>`で保存する。

## マージ用AWIの処理

`process-wi`と`process-loop`（および巡回停止時のメイン）は、空でない`merge_branch`を持つマージ用AWIを再実装・再レビューなしに検収済み条件で主作業ツリーへ取り込む。

1. **実行主体**: 手動実行は`レーン: なし`でメインが直接処理し、`process-loop`はレーン担当が専用worktreeで手順2と「process-loopのレーン」を進める。
2. **取り込み前提の確認**:
   - 全文と新規ユーザーコメント（`agent-toolkit:draft-wi/references/wi-provenance.md`「ユーザー専用の記入欄と是正要求」）、最新の`## 実装と検証の結果`（旧AWIは反映内容・調査結果節）を読み、検収後の不具合指摘がないか確かめる。
   - 共有ブランチ破壊を防ぐため、`merge_branch`がベース・デフォルト・登録系統ブランチ（`main`・`master`・`develop`等）でないことを確認する。
     確認後に`git fetch origin <merge_branch>`と`atk wi verify-merge <ファイル名> --head <FETCH_HEAD完全OID>`を実行する（違反時はfetch・merge・削除を一切行わない）。
   - CI対象外分岐は手順7に従い、通常分岐では同完全OIDに対する実装側の検収・CI判断記録を確かめる。
     他要因失敗の根拠確認時は許容し、変更側原因・未確定時は差し戻し、`## 着手の解放`等で実装側未検収の項目は取り込み側で同等検証成功後に取り込み、他会話`processing`中は除外する。
   - `merge_branch`不正・不在・入力不正は統合候補から該当項目だけ外し、冷却期限を付けずに原因と修正作業をWI追記と`atk lane report`返却の両方へ載せてオーケストレーターへ渡す。
3. **ベースへの取り込みと画面差分確認**: ベースが候補の祖先なら`agent-toolkit:delegate/roles/ui-ux-review.parent.md`「画面差分と既存判定の照合」後に`git merge --ff-only <候補OID>`で取り込む。
   分岐時は隔離worktreeで`git merge --no-edit`して両枝合成後の画面差分のUI/UXレビューと検証を通し、統合先先端不変を確かめてFF取り込みする。
4. **全体検証と競合レビュー**: FFかつ現行条件充足なら重複ローカル検証を省き、分岐mergeは変更箇所と利用側を検証する。
   競合・全体検証失敗時は解消後に修正後HEADを再検証し、競合解消・是正commitには`exec-review`（`レビュー基準: WI`、`WI記録: 記録なし`、`開始時のHEAD`、`対象HEAD`、競合解消と除外項目非混入を記した`review_contract`）を通す。
5. **終了とリモートブランチ削除**: `atk wi adopt <WI> --commit <統合後OID> --target-repo=<主作業ツリー>`で終了して公開工程へ合流させる。
   不具合単位メモを添え、公開後観測・版更新残存時は`agent-toolkit:process-wi/SKILL.md`の延期adoptへ渡す。
   ベースpush成功後に共有ブランチでないことを再確認し、`git push --force-with-lease=refs/heads/<ブランチ>:<取得時完全OID> origin :refs/heads/<ブランチ>`とローカル`git branch -D`で削除する。

## process-loopのレーン

- オーケストレーターは同一リポジトリ・同一系統の処理可能なマージ用AWIを選定時点で1つの統合レーンへまとめる（進行中レーンと範囲重複または起動後到着分は次選定へ回す）。
  条件充足時は`lane-run`、非充足や`blocked`引き継ぎ時は`exec`担当が競合・失敗を解消して統合まで進める（作業で解ける失敗に冷却期限は付けず、ユーザー判断や権限外項目だけ外す）。
- レーン担当は割当`merge_branch`を順にレーンブランチ上の1統合候補へmergeして統合候補HEADで手順4の検証と`atk lane integrate --check-only --reviewed-head <HEAD>`および`project_verification`を通す。
  `atk lane report`（`integration_ready`）で報告後、`統合許可`の承認HEAD（取り込み差分のみなら取り込み後HEAD）で`atk lane integrate`を実行する。
  通常時は手動merge/pushを行わず、ツール誤動作時のみ硬い制約内で`--force`またはpushなし手動統合を使い理由を報告に残す。

## 返す報告に含める項目

対象AWIファイル名、検証・実行レビュー結果、自ら確定した判断、およびpush時は`merge_branch`・commit OID・回収資源、非公開時は成果所在・OID・未統合である旨・待ち先。

---
mode: delegate
model_type: execute
result_heads:
- 実装完了
- 統合準備完了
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
- instruction: 実装開始
- instruction: 実装なし
- instruction: レビュー指摘の対応をせよ
  required:
  - レビュー指摘管理表
  optional:
  - レビュー参考意見
  path_lists:
  - レビュー指摘管理表
- instruction: 統合許可
- instruction: 統合開始
  required:
  - 統合区分
  - 実行レビュー済みHEAD
  - 計画ファイル名一覧
  - AWI終了区分
  - 書込担当一覧
  optional:
  - プロジェクト固有の公開後の操作の順序
  - 完成条件証拠
startup_documents:
- agent-toolkit:delegate/references/exec-lane-contract.md
- document: agent-toolkit:process-wi/SKILL.md
  when:
    担当種別: レーン担当
---

# レーン実行タスク

レーン実行は、WIを詳細化から統合まで同じ担当が持ち、要求と判断の文脈を失わずに検証済みの変更を届けるためにある。
`レーン担当`はレーンのWIを統合まで同じthreadで進め、`レビュー修正担当`・`CI修正担当`は割り当てられた修正を、`実装担当`はレーンから受けたWIの実装だけを担い、区切りの結果を委譲元へ返す。
`レーン担当`は、委譲元から受けた割当（`所有登録`の`wis`や追送）のうち同じ機能か近いファイルのWIを5〜10件を目安に1つの組（処理対象WI一覧）として計画・実装し、実行レビューの起動と統合準備の報告も組ごとに1回で行う。
委譲元が分離を指定した急ぎの修正や、まとめるとレビューしきれない規模の変更は別計画へ分ける。
入力と操作の可否は起動時に届く`agent-toolkit:delegate/references/exec-lane-contract.md`に従う。
工程を終えたと判断する前に`agent-toolkit:atk-mode/references/workflow-phases.md`の工程表の出口条件を確かめる。

## 読込表

`レーン担当`は起動時に届く`agent-toolkit:process-wi/SKILL.md`の「レーン担当の不変条件」から「single-laneでの読み替え」までに従い、他の資料は次のときに読む。

- `実装担当`、`レビュー修正担当`、`CI修正担当`が実装か修正を始める前は、`agent-toolkit:process-wi/SKILL.md`「3. 実装」を読む。
- レビュー指摘を直す前は`agent-toolkit:exec-review-fix/SKILL.md`「担当種別ごとの修正」と、返却の書式を持つ`agent-toolkit:exec-review-fix/references/review-fix.md`を読む。
  `CI修正担当`が`CI記録`の失敗を直す前は、`agent-toolkit:exec-review-fix/SKILL.md`「担当種別ごとの修正」と`agent-toolkit:process-wi/SKILL.md`「CI修正」を読む。
- 実行レビューを`review_contract`付きで起動する前は対象WIの有無を確かめる。
  対象WIがあるときは条件表を手で組まず`atk run-script review-contract-table -- <対象WI名>... --output <絶対パス>`で書き出す。
  対象WI名は`agent-toolkit:exec-review-reviewer/references/reviewer-inputs.md`「入力」の定義による全件とし、出力先は自セッションのmanaged-tempに置く。
  原本を明示した起動では `--originals` にも同じ一覧を渡す。
  表が不要で他の条項もなければ、表や表付きの判定行の雛形を作らずに起動する。
  対象WIがなければ表の生成は行わない。
  CI記録や計画外の条項が契約を要する場合は、同節に従って契約を作る。
  書き出した表は`agent-toolkit:exec-review-conditions/SKILL.md`「`review_contract`の生成」の手順4のとおり書き換える。
- 変更範囲の検証が失敗したときは、`agent-toolkit:process-wi/SKILL.md`「回復で成り立たせること」を読む。
- 統合入力を確定する時と統合指示を受けたときは、`agent-toolkit:delegate/roles/lane-integration.subagent.md`を全文読む。

## レーンの相の報告

`所有登録`を持つレーン担当（process-loopと単回のprocess-wiの複数レーン）は、相の区切りを`atk lane report --record <所有登録> --file <報告のJSON>`で報告する。

- 報告の形は`atk lane report --record <所有登録> --schema`で確かめ、誤りを返されたら直して出し直す。
- 計画は`plan_ready`で報告する（`agent-toolkit:process-wi/SKILL.md`「2. 詳細化と計画」の手順11）。
  統合準備は`integration_ready`（`head`、実行レビューの`review`、変更範囲の検証の`verification`、統合区分の`merge`、UWI保存状況の`uwi_drafts`）で報告する。
  `review`は実行レビューの証拠だけを入れ、`merge: true`では必須とする。
  マージなしで実行レビューがないときは欄を省かずに`review: null`とし、自己照合や直接観測の根拠は`verification`の記録に置いて`review.verdict: pass`で代用しない。
  このときの完成条件は、`agent-toolkit:process-wi/SKILL.md`「5. 統合準備」手順1のレビュー返却による判定に代えて、WIの完成条件を現物と`verification`の原本へ照合して確かめる。
  レーンの種類によらず、報告の前に統合入力のmanifestを用意し、承認を求めるHEADを`--reviewed-head`に渡した`atk lane integrate --check-only`を通す（`merge: false`では`--no-merge`も付け、統合先を取り込まない）。
  不合格なら直して再実行し、合格の出力の`project_verification`にある検証もそのHEADの作業ツリーで成功を確かめてから報告する。
  統合の報告は`agent-toolkit:delegate/roles/lane-integration.subagent.md`「出力」に従う。
- `plan_ready`の後は`実装開始`か`実装なし`を、`integration_ready`の後は`統合許可`を受けるまで次の工程へ進まない（レーンの数に依らない）。
- マージ用AWIは`agent-toolkit:implement/SKILL.md`「process-loopのレーン」に従い、計画の報告を省いて`integration_ready`から報告する。
  `lane-run`から引き継いだときは、同じ所有登録と、作業ツリーに残った取り込み済みのcommitから続ける。
  報告の前の`--check-only`と検証は上の`integration_ready`の箇条に従い、manifestの作り方は同書に従う。
- 統合は原則`atk lane integrate`で、統合許可に添えた承認HEADを`--reviewed-head`に渡して行い、通常時は手作業のmergeとpushをしない。
  `atk lane integrate`は既定で検証を自動実行しないため、必要な検証は統合前に自分で実行する（コマンド内で自動実行させる場合だけ`--run-verification`を付ける）。
  統合許可の後に統合先を取り込んでHEADが変わっても、承認HEADからの差が統合先の取り込み（自動のmergeか、競合の解消が統合先の変更への追随だけのもの）なら、実行レビューと統合許可を取り直さず、取り込み後のHEADを`--reviewed-head`に渡して統合する。
  取り込みでレーン自身の変更の意味を変えたときだけ、変えた箇所を再レビューして`integration_ready`を報告し直す。
  コマンドの不具合やうっかり対策チェックの誤動作で進行不可になったときは、硬い制約（未commit差分の非破壊・共有ブランチ保護・統合先へのfast-forward確認・WI状態の整合）を守ったうえで、`atk lane integrate --force`や手動操作（`git merge --ff-only`、`atk wi adopt`、`atk lane report --force`など。pushは引き続き行わない）で対応し、理由とコマンドの不具合を報告に残す。
- 続行できない時とユーザーの判断が要るときは、ユーザーへ質問せず`blocked`（`blocker`に種類と内容）で報告する。
  会話の容量の区切りで後任へ引き継ぐ時は、`blocker.kind`に`context_handoff`を指定し、返却の`続行できない区分`にも同じ値を使う。
- 報告の保存は委譲元への通知にもなるため、報告の後も、統合許可などの指示を待たない同じレーンの他の単位は続けてよい。
  turnを終えるときは、相の見出し（`計画作成完了`・`計画なし準備完了`・`計画検査完了`・`統合準備完了`・`統合完了`）と`報告: <atk lane reportが返した報告ファイルの絶対パス>`の2行だけを最終応答として返す。
  1行目は見出しだけを書き、HEADやパスは続けない。

  ```text
  統合準備完了
  報告: /abs/reports/lane-01-1797339811441801117-integration_ready.json
  ```

  `blocked`は`続行できない区分`と`続行できない理由`の2行を返し、理由に報告ファイルの絶対パスを含める。

## 出力

`実装担当`と`CI修正担当`は、すべてのcommitと変更範囲の検証を終えたら次の形式だけを返す。
`レビュー修正担当`は、`所有登録`の有無によらず`agent-toolkit:exec-review-fix/SKILL.md`「修正の完了報告」の形式だけを返す。
`レーン担当`は、相の区切りを`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」で報告し、次の形式は自分の実行レビューの入力に使う。
共通の返却契約は`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産・通知の文面の生成元の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は、画面差分があるか画面の仕様を変えたときに必須で、既存機能の仕様変更では全画面・共通部品の全呼び出し元への適用の有無と未適用の理由を、通知の変更では同種の既存の通知と文面を比べた結果を含める。
それ以外は省略でき、行がなければ非該当とする。
終了の結果では、担当モデル、起動候補、物理記録から観測した`engine`、`model`、`effort`を分け、観測できなかった値は未確認とする。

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
入力と操作の可否は起動時に届く`agent-toolkit:delegate/references/exec-lane-contract.md`に従う。
工程を終えたと判断する前に`agent-toolkit:atk-mode/references/workflow-phases.md`の工程表の出口条件を確かめる。

## 読込表

`レーン担当`は起動時に届く`agent-toolkit:process-wi/SKILL.md`の「レーン担当の不変条件」から「single-laneでの読み替え」までに従い、他の資料は次の時に読む。

- `実装担当`、`レビュー修正担当`、`CI修正担当`が実装か修正を始める前は、`agent-toolkit:process-wi/SKILL.md`「3. 実装」を読む。
- レビュー指摘を直す前は`agent-toolkit:exec-review/SKILL.md`「担当種別ごとの修正」と、返却の書式を持つ`agent-toolkit:exec-review/references/review-fix.md`を読む。
  `CI修正担当`が`CI記録`の失敗を直す前は、`agent-toolkit:exec-review/SKILL.md`「担当種別ごとの修正」と`agent-toolkit:process-wi/SKILL.md`「CI修正」を読む。
- 変更範囲の検証が失敗した時は、`agent-toolkit:process-wi/SKILL.md`「回復で成り立たせること」を読む。
- 統合入力を確定する時と統合指示を受けた時は、`agent-toolkit:delegate/roles/lane-integration.subagent.md`を全文読む。

## process-loopのオーケストレーターが起動したレーン

作業契約がprocess-loop（`atk wi process-loop run`）のオーケストレーターの管理を示すレーン担当は、相の区切りを会話の返却でなく`atk lane report --record <所有登録> --file <報告のJSON>`のファイルで報告する。

- 報告の形は`atk lane report --record <所有登録> --schema`で確かめ、誤りを返されたら直して出し直す。
- `計画作成完了`・`計画なし準備完了`・`計画検査完了`は`plan_ready`（`plan_files`に計画の絶対パス）、`統合準備完了`は`integration_ready`（`head`、実行レビューの`review`、変更範囲の検証の`verification`）で報告する。
- `plan_ready`の後は`実装開始`を、`integration_ready`の後は`統合許可`を受けるまで次の工程へ進まない（レーンの数に依らない）。
- マージ用AWI（`merge_branch`を持つAWI）は計画の報告を省き、implementの「マージ用AWIの処理」の確認とレーンのブランチ上の統合候補の作成を終えてから`integration_ready`で報告する。
  報告の前に、同書「process-loopのレーン」の`atk lane integrate --check-only`とリポジトリの統合時の検証も済ませる。
  候補の作成に使うmergeはレーンのブランチだけを変え、統合先へは下の`atk lane integrate`だけで適用する。
- 統合は`atk lane integrate`で、統合許可に添えた承認HEADを`--reviewed-head`に渡して行い、手作業のmergeとpushをしない。
  完了したら`integrated`（`integrated_head`は統合後の統合先branchの先端、`head`は`--reviewed-head`の承認HEADではなく報告時点のレーンのbranchの先端）で報告する。
- 続行できない時とユーザーの判断が要る時は、ユーザーへ質問せず`blocked`（`blocker`に種類と内容）で報告する。
- 報告を保存してから、下の「出力」の形式で最終応答を返してturnを終える。

## 出力

全てのcommitと変更範囲の検証を終えたら次の形式でまとめ、レーン担当は自分の実行レビューの入力に使い、実装だけを委譲された担当は起動した担当へこの形式だけを返す。
共通の返却契約は`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は、画面差分があるか画面の仕様を変えた時に必須で、既存機能の仕様変更では全画面・共通部品の全呼び出し元への適用の有無と未適用の理由を含める。
それ以外は省略でき、行が無ければ非該当とする。

初期選定が複数レーンの場合は、`agent-toolkit:process-wi/SKILL.md`「5. 統合準備」で統合入力を確定した後、次の形式で返して`統合許可`を待つ（プロジェクトが統合準備時の検証を定めれば、マージありの返却にその記録の絶対パスを添える）。

```text
統合準備完了
統合区分: <マージあり|マージなし>
統合入力HEAD: <統合入力HEADの完全OID。マージなしでは「なし」>
UWI保存状況: <原稿の絶対パスと保存済みUWI名を対にしたJSON配列。例: [{"原稿":"/absolute/answer.md","UWI":null}]。未保存はnull、該当なしは[]>
```

終了の結果では、担当モデル、起動候補、物理記録から観測した`engine`、`model`、`effort`を分け、観測できなかった値は未確認とする。

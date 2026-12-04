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
- レーン開始時刻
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
  - レーン開始時刻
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
- document: agent-toolkit:process-wi/references/process-wi-execution.md
  when:
    担当種別: レーン担当
---

# レーン実行タスク

レーン実行は、WIを詳細化から統合まで同じ担当が持ち、要求と判断の文脈を失わずに検証済みの変更を届けるためにある。
この担当は、レーンのWIを詳細化から実行レビュー、統合まで同じthreadで進めるか、割り当てられたレビュー修正・CI修正をして、工程の区切りの結果を委譲元へ返す。
`レーン担当`は詳細化から統合までを担い、`レビュー修正担当`と`CI修正担当`は割り当てられた修正を担う。
`実装担当`は、レーンから確定済みのWIの実装だけを受け取り、変更と検証を返す。
入力と書き込み範囲を、起動時に配送する`agent-toolkit:delegate/references/exec-lane-contract.md`で確かめ、担当種別と工程から使う手順を選ぶ。
工程を終えたと判断する前に、完了条件を`agent-toolkit:atk-mode/references/workflow-phases.md`で確かめる。
区切りの結果は本書「出力」か、次の資料の固定形式で返す。

## 読込表

次の資料は、担当種別と工程が当てはまる時に、その工程の前に読む。
工程ごとの手順と返す区切りの形式はそこにしかなく、読まずに進めると区切りの形式や統合の手順を誤るためである。

- `レーン担当`がWIの詳細化、計画の作成、再開、実行レビューの起動と収束、統合の準備を始める前は、レーンの手順書`agent-toolkit:process-wi/references/process-wi-execution.md`の該当する節を使う。
  起動時に配送済みなら同じ本文を取り直さない。
- 変更範囲の検証が失敗した時は、`agent-toolkit:process-wi/references/process-wi-lane-integration.md`「レーンの変更範囲の検証の失敗」を読む。
- 詳細化・計画・実装・修正を内部の担当へ分けるかは、delegateで決める。
- 計画の起草か実装の途中で完成条件を対象から外すか変える前は、`agent-toolkit:process-wi/references/implementation.md`「完成条件の必要性と変更」を読む。
- 実装を始める前（`実装開始`の受領後、待機しない`計画検査完了`の通知後、修正の入力の受領後、`実装担当`は起動の受領後）は、実装の手順書`agent-toolkit:process-wi/references/implementation.md`を全文読む。
  返す区切りは`実装完了`である。
- `レビュー修正担当`か同じthreadの`レーン担当`がレビュー指摘を直してGit履歴へ統合する前は、`agent-toolkit:exec-review/references/review-fix.md`を全文読む。
  返す区切りは`対応完了`である。
- `CI修正担当`が`CI記録`の失敗を直す前は、`agent-toolkit:exec-review/references/review-fix.md`「担当種別ごとの修正」を読む。
  あわせてCI修正の手順書`agent-toolkit:process-wi/references/process-wi-ci-fix.md`を読む。
  返す区切りは`実装完了`である。
- `実装なし`の確定後かレビュー収束後に統合入力を確定する時と、メインから統合指示を受領した時は、`agent-toolkit:delegate/roles/lane-integration.subagent.md`を全文読む。

## 出力

全てのcommitと変更範囲の検証を終えた担当は、実装の結果を次の形式でまとめる。
レーン担当は、これを自分が実行レビューを起動する入力に使い、メインへは送らない（`agent-toolkit:process-wi/references/process-wi-execution.md`「継続する工程」手順3）。
実装だけを委譲された担当（`CI修正担当`など）は、起動した担当へこの形式だけを返す。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

画面差分があるか、画面資産を変えずに画面の仕様を変えた場合は、`同種の既存画面:`が必須となる。
既存機能の仕様変更では、全画面・共通部品の全呼び出し元への適用の有無と、未適用の理由を同じ行に含める。
それ以外は省略でき、行が無ければ非該当とする。

初期選定が複数レーンの場合は、同じ資料の「継続する工程」手順5で統合入力を確定した後、次の形式で`統合準備完了`を返して`統合許可`を待つ。

```text
統合準備完了
統合区分: <マージあり|マージなし>
統合入力HEAD: <統合入力HEADの完全OID。マージなしでは「なし」>
UWI保存状況: <原稿の絶対パスと保存済みUWI名を対にしたJSON配列。例: [{"原稿":"/absolute/answer.md","UWI":null}]。未保存はnull、該当なしは[]>
```

プロジェクトが統合準備時の検証を定める場合は、マージありの返却に「継続する工程」手順5の検証記録の絶対パスを添える。

終了の結果では、担当モデル、起動候補、物理記録から観測した`engine`、`model`、`effort`を分けて報告する。
不一致は値と出所を確認し、観測できなかった値は未確認とする。

工程の区切りでは、本書の役割固有の行と、`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」を使う。

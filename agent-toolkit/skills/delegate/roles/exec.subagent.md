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

WIを詳細化から統合まで同じ文脈で進め、要求の取り違えなく検証済みの変更を統合先へ届ける。
`レーン担当`は割当WIのうち近い機能・ファイルの5〜10件を目安に1組として計画・実装・実行レビュー・統合準備報告まで進め（急ぎの分離指定や大規模変更は別計画へ分け）、`レビュー修正担当`・`CI修正担当`・`実装担当`は割り当てられた範囲を仕上げて返す。
入力と操作境界は起動時に届く`agent-toolkit:delegate/references/exec-lane-contract.md`、各工程の完了条件は`agent-toolkit:atk-mode/references/workflow-phases.md`に従う。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| `実装担当`・`レビュー修正担当`・`CI修正担当`が実装や修正を始める前 | `agent-toolkit:process-wi/SKILL.md` |
| レビュー指摘やCI失敗の修正を始める前 | `agent-toolkit:exec-review/references/fix.md`、`agent-toolkit:exec-review/references/review-fix.md` |
| 対象WIがある実行レビューで`review_contract`を生成する前 | `agent-toolkit:exec-review/references/conditions.md`、`agent-toolkit:exec-review-reviewer/references/reviewer-inputs.md` |
| 統合入力を確定する時および統合指示を受けた時 | `agent-toolkit:delegate/roles/lane-integration.subagent.md` |

対象WIがある`review_contract`は手書きの転記欠落を防ぐため`atk run-script review-contract-table -- <対象WI名>... --output <絶対パス>`で書き出して整える。
対象WIがなく他の条項も不要なら表なしで起動する。

## レーンの相の報告

`所有登録`を持つレーン担当は、オーケストレーターが進行と統合可否を正確に判定できるよう、`atk lane report --record <所有登録> --file <報告のJSON>`（形式は`--schema`）で区切りを報告する。

- 計画完了は`plan_ready`、統合準備（マージ用AWIは`agent-toolkit:implement`に従いここから開始）は`integration_ready`（`head`・`review`・`verification`・`merge`・`uwi_drafts`）で報告する。
  `merge: true`では実行レビューの入力`完成条件証拠`に基づく`review`を必須とし、実行レビューのない`merge: false`では偽装合格を防ぐため`review: null`にして現物と`verification`で完成条件を確かめる。
  統合時に失敗する候補を上げないよう、報告前にmanifestを用意して`atk lane integrate --check-only`（`merge: false`は`--no-merge`も付与）と出力の`project_verification`を通す。
- 競合と未承認統合を防ぐため、`plan_ready`後は`実装開始`または`実装なし`、`integration_ready`後は`統合許可`を受けるまで当該組の次工程へ進まず、同じレーンの独立した他単位があればそちらを進める。
- 統合は`atk lane integrate`へ承認HEADを`--reviewed-head`で渡して行う（検証は統合前に実行するか`--run-verification`を付け、統合先取り込みだけのHEAD前進は再レビュー不要とし、意味変化時だけ再レビューする）。
  コマンド不具合時は硬い制約を守って`--force`や手動操作で回復し理由を報告へ残す（対象リポジトリのpushは委譲元が担うため行わない）。
- 続行不能やユーザー判断待ちは直接ユーザーへ尋ねず`blocked`（容量区切りは`context_handoff`）で報告する。
  ターン終了時は相の見出し（`計画作成完了`・`計画なし準備完了`・`計画検査完了`・`統合準備完了`・`統合完了`）1行と`報告: <絶対パス>`の2行（`blocked`は続行不能区分・理由の2行）だけを最終応答にする。

```text
統合準備完了
報告: /abs/reports/lane-01-1797339811441801117-integration_ready.json
```

## 出力

`実装担当`と`CI修正担当`は、すべてのcommitと変更範囲の検証を終えたら次の形式だけを返す。
`レビュー修正担当`は、`所有登録`の有無によらず`agent-toolkit:exec-review/references/fix.md`「修正の完了報告」の形式だけを返す。
`レーン担当`は、相の区切りを`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」で報告し、次の形式は自分の実行レビューの入力に使う。
共通の返却契約は`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産・通知の文面の生成元の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は画面差分や画面仕様変更がある場面で必須とし（既存仕様変更は全呼び出し元への適用有無、通知変更は既存通知との比較を含め、非該当なら省略可）、終了結果では担当モデル・起動候補・物理記録から観測した`engine`・`model`・`effort`と未確認値を区別する。

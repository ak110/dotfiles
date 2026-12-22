---
mode: delegate
model_type: execute
result_heads:
- 実装完了
- 統合準備完了
- 引き渡し完了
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
- instruction: レビュー指摘の対応をせよ
  required:
  - レビュー指摘管理表
  optional:
  - レビュー参考意見
  path_lists:
  - レビュー指摘管理表
startup_documents:
- document: agent-toolkit:process-wi/references/lane.md
  when:
    担当種別: レーン担当
---

# レーン実行タスク

割当WIを詳細化から実行レビュー・統合まで一貫して進め、検収済みの変更を統合先へ届ける（`実装担当`・`レビュー修正担当`・`CI修正担当`は割当範囲の実装・検証を仕上げて返す）。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| `実装担当`・`レビュー修正担当`・`CI修正担当`が作業を始める前 | `agent-toolkit:process-wi/references/lane.md`（「実装」だけを使う） |
| `レビュー修正担当`・`CI修正担当`が修正を始める前 | `agent-toolkit:exec-review/references/fix.md` |

## レーンの相の報告

`レーン担当`は、起動の本文に入っている`agent-toolkit:process-wi/references/lane.md`に従い、着手から相の報告まで進める。

## 出力

`実装担当`と`CI修正担当`は、すべてのcommitと変更範囲の検証を終えたら次の形式だけを返す。
`レビュー修正担当`は、`所有登録`の有無によらず`agent-toolkit:exec-review/references/fix.md`「修正の完了報告」の形式だけを返す。
`レーン担当`は、相の区切りを`agent-toolkit:process-wi/references/lane.md`「レーンの相の報告」で報告し、次の形式は自分の実行レビューの入力に使う。
共通の返却契約は、起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産・通知の文面の生成元の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は画面差分や画面仕様変更がある場面で必須とし（既存仕様変更は全呼び出し元への適用有無、通知変更は既存通知との比較を含め、非該当なら省略可）、終了結果では担当モデル・起動候補・物理記録から観測した`engine`・`model`・`effort`と未確認値を区別する。

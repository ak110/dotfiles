---
mode: delegate
model_type: execute
result_heads:
- 統合完了
required_inputs:
- 統合区分
- 実行レビュー済みHEAD
- 計画ファイル名一覧
- AWI終了区分
- 書込担当一覧
optional_inputs:
- 完成条件証拠
- プロジェクト固有の公開後の操作の順序
writes_worktree: true
---

# レーン統合タスク

検収済みのレーン成果を基準ブランチへfast-forward統合し、計画とWIの採否状態を確定させる（`atk lane integrate --help`と`agent-toolkit:process-wi/references/integration.md`に従う）。

## 処理

1. `マージあり`では完成条件達成と必要な変更範囲の検証（`verification_records`の同一tree再利用可）を確認して`atk lane integrate`を実行し、`所有登録`が`phase: finalized`になったことを確かめる。

### 複数レーンの集約

`統合許可`で`集約の代表:`と`集約するレーン:`を受けた代表レーンは、専用worktreeで対象レーンを合成して`atk lane integrate --check-only`と変更範囲の検証を1回実行する。
成功後に代表manifestで一括fast-forwardし（他レーンは`--no-merge`で最終化）、合成検証が失敗した場合は半分ずつ切り分けて原因レーンを除外し残りを検証・統合する。

## 出力

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`（`--schema`準拠、`integrated_head`は統合先先端、`head`はレーン先端）で保存する。
`outcome.agent_docs`には代表・単一マージありのみ統合先worktreeでの`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`のJSON配列を入れ、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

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

検収済みのレーン成果を基準ブランチへfast-forwardで届け、計画とWIの採否状態を実成果と一致させる（pushと公開は委譲元が担う）。
着手前に`agent-toolkit:process-wi/SKILL.md`「レーンの統合」と`agent-toolkit:process-wi/references/integration.md`および`atk lane integrate --help`を確かめる。

## 入力

レーン担当（`agent-toolkit:delegate/roles/exec.subagent.md`）の起動時に受け取った`所有登録`・`統合先worktree`・`統合先branch`・`引き継ぎ記録先`と、継続指示の入力を使う。

## 処理

1. `マージあり`では`agent-toolkit:exec-review/references/conditions.md`「統合時の完成条件判定」（コマンドは`agent-toolkit:exec-review/references/review-record.md`）を確かめる。
   さらに`agent-basics:check-execution`で必要な検証範囲（`agent-toolkit:publish-changes`のCI分担比較と`verification_records`による同一tree成功の再利用を含む）を統合前に実行し、`atk lane integrate`で統合する。
2. 競合や検証失敗は`agent-toolkit:process-wi`「回復で成り立たせること」に従う。
   コマンド不具合や誤検出時は硬い制約（未commit差分の非破壊・共有ブランチ保護・fast-forward確認・WI状態整合）を守って`--force`や手動統合（`atk lane report --force`で`finalized`へ整合）で回復し、理由を報告へ残す。
3. `adopt`・`reject`のメモを`agent-toolkit:manage-wi/SKILL.md`「終了」と`AWI終了区分`に沿って整え、`所有登録`が`phase: finalized`になったことを確かめる。

### 複数レーンの集約

`統合許可`の補足で`集約の代表:`と`集約するレーン:`を受けた場面では、統合時の検証重複を省くため代表レーンが一括合成して検証し、他レーンは手順3の最終化だけを行う。

1. 代表レーンは各レーンの原HEAD・証拠・所有登録とベース完全OIDを保ったまま専用worktreeで通常のmergeにより合成する。
   短い確認と`atk lane integrate --check-only`の`publication_commit_format`（公開基点と追跡refの一致を含む）を通したうえで、変更範囲の検証を1回で実行する。
2. 成功したら代表レーンのmanifestで一括fast-forwardする（ベース前進時は先端へ合わせて差分証拠だけ取り直し、別worktree合成時は承認済み`--candidate-record`を使う）。
   他レーンは承認HEADのまま`atk lane integrate --no-merge --reviewed-head <承認HEAD>`と空の`verification`で最終化する。
3. 合成検証が失敗したら半分ずつ組み直して原因レーンを特定し（両半分成功時は再試行で相互作用か一時失敗かを切り分け）、原因レーンを除いた残りで同じ完全OIDの検証成功を確かめてから取り込む。

## 出力

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`（`--schema`準拠、`integrated_head`は統合先先端、`head`はレーン先端）で保存する。
`outcome.agent_docs`には代表・単一マージありのみ統合先worktreeでの`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`のJSON配列を入れ、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

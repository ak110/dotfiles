# 実行レビューの起動入力とHEADの比較

## 内部の群

| 入力 | 対応する情報 |
| --- | --- |
| `計画` | 群が担当する計画（複製時は原本と割当対応を含む） |
| `対象ファイル限定` | 群が担当するファイル |
| `review_contract` | WI条件の群割当と除外理由を含む契約 |
| 検証の記録 | 固定した保存HEADでの検証原本 |

## 複数の計画

| 項目 | 形式 |
| --- | --- |
| `計画` | 計画の絶対パスのJSON配列 |
| `review_contract` | 単位ごとに1つ（計画名とAWIごとの要求行を含む） |
| 指摘管理表・返却 | 単位ごとに1つ |

## CI記録だけを基準とする起動

| 項目 | 値 |
| --- | --- |
| `レビュー基準` | `CI記録` |
| `CI記録` | process-wiのCI修正で記録する7項目 |
| `修正系列の開始時のHEAD` | その系列の開始時のHEAD |
| `原因commitOID` | 失敗の原因commitの完全OID |
| `review_contract` | 保存先か、`agent-toolkit:exec-review/references/conditions.md`「review_contractの書式」の直接契約 |

## 後任の起動

| 項目 | 形式 |
| --- | --- |
| `前回確認版` | 引き継ぎ再レビュー専用。前回の開始時点とHEAD（Git管理外は識別子と本文複製）の記録絶対パス |
| `rewrite_map` | `extra_params`のフィールド |

```sh
atk review-table show <前の表の絶対パス> --format=jsonl
atk review-table add <新しい表の絶対パス> --round <番号> --track exec-review --items-file <指摘原稿の絶対パス>
```

## HEADの比較コマンド

前回のレビューHEAD `R`、最新HEAD `H`、開始時のHEAD（rebase時は新基点）`<基点>`を使う。

| 出力 | コマンド |
| --- | --- |
| WIの判定対象commit候補 | `git log --grep "WI: <ファイル名>"` |
| commitの変更ファイル | `git show --name-only --format= <commit>` |
| 判定対象commitの対応（`=`は同一） | `git range-diff <開始時のHEAD>..<R> <基点>..<H>` |
| レビューHEAD以降の変更ファイル | `git diff --name-only <R> <H>` |
| 統合先取込mergeの解消内容（空は自動merge） | `git show --remerge-diff --format= <merge commit>` |

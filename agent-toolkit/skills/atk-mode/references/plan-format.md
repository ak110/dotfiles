# 処理対象WI一覧の形式

計画を作る担当と後続の担当が、1つの作業で扱う対象WIを取り違えずに共有し、ユーザーの要求を漏れなく進められるようにするための形式である。
処理対象WI一覧の構成、凍結、起草の雛形を定める。
処理対象WI一覧は、1つの作業で扱うWIを列挙する文書である。
計画の中身（反映内容、原因分析、調査結果、完成条件など）は対象WIの本文に置き、一覧へ書き写さない（作り方は`agent-toolkit:atk-mode/playbooks/write-plan.md`）。
構成は`atk run-script wi-processing-list-create`、`atk run-script wi-processing-list-check`、`atk wi-processing-lists commit`がこの形式を使う。
frontmatterと見出しの書式が違う場合は診断が直し方を示す。

計画を構成するファイルは次の呼称で区別する。

| 呼称 | 実体 |
| --- | --- |
| 処理対象WI一覧 | `<計画名>.md` |
| 実行レビュー指摘管理表 | `<計画名>.exec-review.tsv` |
| 処理対象WI一覧と付属記録 | 一覧、同じstemの実行レビュー指摘管理表とWI実装commitの対応記録（`<計画名>.wi-commits.jsonl`）。旧形式では`<計画名>.bugs.md`も付属する |

## 計画ファイルの構成

処理対象WI一覧は、frontmatterとH1の主題だけを持ち、H1の後に本文と見出しを置かない。

- `launch_route`: 起動経路（`process-wi`のレーン、`process-wi single-lane`、メインによる起動など）。
- `target_repo`: `wi-processing-list-check`の`--work-dir`のGitルートと同じ絶対パス（`process-wi`のレーンでは専用worktree）。
- `related_wis`: 作業で扱う対象WIのファイル名の一覧。

対象WIの本文が実装と実行レビューの基準である。
本文を詳細化するAWIは、計画を作る前に `atk wi edit --detail` で変更した本文を保存する（`write-plan.md`「詳細化」）。
`wi-processing-list-check` は、一覧のWI本文をprivate-notesから読み、印が必要なAWIの印と、編集するエージェント向け文書のパス（`--agent-rule-path`）を検査する。
`source: user` には事前の印を求めない。
変更範囲の検証コマンド、進捗、検証結果、再開の情報、詳細化しないWIの`形式検証の判定:`の行は、引き継ぎ記録へ書く（`agent-toolkit:atk-mode/references/work-contract.md`「引き継ぎ記録」）。
予測補正記録は対象AWIの本文へ保存する（`agent-toolkit:atk-mode/references/process-wi-selection-estimates.md`「予測補正記録」）。
WI実装commitの対応は対応記録ファイル（`agent-toolkit:atk-mode/references/commit-wi-records.md`）へ保存する。

実装着手後は、計画に載せたAWIの基準本文を変えない。
エージェント環境の `atk wi edit` はprocessingの項目の通常の本文置換を拒否し、所有者による着手前の詳細化は `write-plan.md`「詳細化」の条件で受け付ける。
この検査は計画の有無を使わない。
保留中の詳細化済みAWIとimplementが保留で保存したAWIの本文置換も拒否する。
implementのAWIは、`merge_branch`と`merge_commit`を加えるマージ用への更新（`agent-toolkit:atk-mode/playbooks/implement.md`手順7、実行レビューの収束後）だけを受け付ける。
実装中に確定した要件の変更と、記述の不整合に採った解釈は、実行レビュー指摘管理表へ記録する（基準を直すと実行レビューの指摘になり、不要な往復が生じるため）。
凍結の後は、既存のレビュー指摘管理表と`review_contract`の原本を保持する。

## 保持・不変性・完全復元の契約

保持、不変性、完全復元を詳細化するWI本文の契約かユーザー確認の選択肢へ書く場合は、確定する前に、採る入力形式がその不変性を表現できるかを確かめる。
データが経由する既存の処理（保存、読み込み、UI、エディターなど）が意図しない変換（再シリアライズ、トリム、値の補完や正規化など）を加えないかも、対象の実装コードで確かめる。
契約、完成条件、選択肢には、不変とする対象、許容する変換、不変性が成り立つ範囲を、食い違いの無い同じ条件で書く。

## 復元・巻き戻し型の変更

過去の状態へ戻す変更と、過去の契約を撤去する変更では、次を調べて`## 反映内容と反映先`へ書く。

- 対象項目ごとに導入された目的を調べ、維持、修正、撤去のどれにするかを項目別に判定する。
- 現在の状態が、過去に失われた後に意図して確立されたものかを、後続のcommitの履歴、利用側が観測する仕様、実装のコメントなどで確かめる。
  意図した再設計なら復元の対象から外し、その根拠を書く。
- 由来は記述の単位で追跡する。
  現存する値は`git blame -L`、削除された値は`git log -S`で特定した削除commitの親commitに対するblame、再導入された値は現在の行と過去の削除元の両方を調べる。
  最終更新者か`git log -S`の最新の結果だけを根拠に導入元を決めると、再導入の前の目的を取り違える。
- 過去の方式へ戻す変更では、その方式を前提に後から加えた回避策、条件分岐、例外処理、運用の規定を、導入commit以降の履歴と方式名の検索で列挙する。
  復元の後に前提が成り立たなくなるものは撤去か修正を同じWIに含め、維持するものは復元の後も前提が成り立つ根拠を書く。

## 初回起草の雛形

次の雛形の`< >`とfrontmatterを案件の値へ置き換えて原稿を作り、`atk run-script wi-processing-list-create`へ渡す。

```md
---
launch_route: <skillまたは起動経路>
target_repo: /absolute/repository/path
related_wis:
  - 20260831-000000-001.md
---

# <計画主題>
```

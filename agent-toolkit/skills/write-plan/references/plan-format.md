# 処理対象WI一覧の形式

処理対象WI一覧は、後続の担当に対象WIの一覧を渡す索引である。
実装と検収の基準は各WIの本文、付属の記録は次の表のファイルに置く。
作成の手順はwrite-planの本文にある。
形式は`atk run-script wi-processing-list-create`、`atk run-script wi-processing-list-check`、`atk wi-processing-lists commit`が使う公開契約であり、診断が修正先を示す。

計画を構成するファイルは次の呼称で区別する。

| 呼称 | 実体 |
| --- | --- |
| 処理対象WI一覧 | `<計画名>.md` |
| 実行レビュー指摘管理表 | `<計画名>.exec-review.tsv` |
| 処理対象WI一覧と付属記録 | 一覧と同じstemの実行レビュー指摘管理表 |

## 処理対象WI一覧の構成

処理対象WI一覧は、frontmatterとH1の主題だけを持ち、H1の後に本文と見出しを置かない。

- `launch_route`: 起動経路（`process-wi`のレーン、`process-wi single-lane`、メインによる起動など）。
- `target_repo`: `wi-processing-list-check`の`--work-dir`のGitルートと同じ絶対パス（`process-wi`のレーンでは専用worktree）。
- `related_wis`: 作業で扱う対象WIのファイル名の一覧。

実行基盤のコードを変える新規の計画では`--runtime-change`を付け、本文か引き継ぎ記録の`基盤の影響範囲:`の欄も検査させる（意味は`agent-basics:design-standards/SKILL.md`「設計案の予備選別」）。

エージェント環境の `atk wi edit` は、計画の有無によらず、保留中の詳細化済みAWIとimplementが保留で保存したAWIの本文置換を、`merge_branch`を加えるマージ用への更新（implementで実行レビューの収束後に行う）を除き拒否する。

## 初回起草の雛形

frontmatterとH1だけを持つ原稿の例。

```md
---
launch_route: <skillまたは起動経路>
target_repo: /absolute/repository/path
related_wis:
  - 20260831-000000-001.md
---

# <計画主題>
```

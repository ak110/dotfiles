# 処理対象WI一覧の形式

処理対象WI一覧は後続の担当へ対象WI一覧を渡す索引であり、実装と検収の基準は各WI本文、付属記録は下表のファイルに置く（作成手順は`agent-toolkit:write-plan/SKILL.md`）。
形式は`atk run-script wi-processing-list-create`・`atk run-script wi-processing-list-check`・`atk wi-processing-lists commit`の公開契約であり、不備時は診断が修正先を示す。

| 呼称 | 実体 |
| --- | --- |
| 処理対象WI一覧 | `<計画名>.md` |
| 実行レビュー指摘管理表 | `<計画名>.exec-review.tsv` |
| 処理対象WI一覧と付属記録 | 一覧と同じstemの実行レビュー指摘管理表 |

## 処理対象WI一覧の構成

WI本文との二重管理と自動チェック失敗を防ぐため、処理対象WI一覧はfrontmatterとH1の主題だけを持ち、H1の後に本文と見出しを置かない。

- `launch_route`: 起動手段（`process-wi`のレーン、`process-wi single-lane`、メインによる起動など）。
- `target_repo`: `wi-processing-list-check`の`--work-dir`のGitルートと同じ絶対パス（`process-wi`のレーンでは専用worktree）。
- `related_wis`: 作業で扱う対象WIのファイル名の一覧。

実行基盤のコードを変える新規の計画では`--runtime-change`を付け、本文か引き継ぎ記録の`基盤の影響範囲:`欄も確認させる（意味は`agent-basics:design-standards/SKILL.md`「設計案の予備選別」）。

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

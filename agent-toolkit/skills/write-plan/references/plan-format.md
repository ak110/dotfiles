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
| 処理対象WI一覧と付属記録 | 一覧と同じstemの実行レビュー指摘管理表と、該当する場合の先行計画間の引継ぎの証拠。旧形式では`<計画名>.bugs.md`も付属する |

## 先行計画間の引継ぎ

引継ぎの記録は、現在の一覧と同じstemの `<計画名>.prior-handoffs.json`（引継ぎ対象の一覧）と `<計画名>.prior-handoff-review.json`（独立担当が返す検収の原本）の2つで、計画と一緒に保存する。
独立担当は、計画の作成者とレーン担当から独立して引継ぎを検収する担当である。

両方のJSONオブジェクトに `lane`（例: `lane-08`）と `handoffs`（配列）を置き、各行に `wi`（WIの完全なファイル名）、`before` と `after`（旧・後続の保存計画）を持つ。
`before` と `after` は `plan`（`private-notes` からの相対パス）、`revision`（その計画を追加した完全なcommit OID）を持つ。
独立担当が返す `.prior-handoff-review.json` のトップレベルに、担当の識別子を空白だけではない文字列とする `reviewer` を1回だけ持つ。
引継ぎ対象の一覧 `.prior-handoffs.json` と、独立検収原本の各 `handoffs` 行は `reviewer` を持たない。
独立担当が判定した行は `scope` に `plan-handoff` を持ち、承認した行は `decision` に `approved` を持つ。
検査は両方を読み、WIと両保存版が一致する承認が1つあることを照合する。
検査は一覧と保存commitの先後、対象WI、レーン、worktreeを照合する。
正式な引継ぎを持たない新規計画の重複や、全ての先行記載を引継ぎでつなげられない重複は拒否する。

統合後の再開でWIを補う計画の保存前検査では、両方の記録の `after` は `revision` に代わる `sha256`（改行をLFにそろえた計画本文のSHA-256）と、作成日と名前に対応する保存予定先 `plan` を持つ。
検査はこの値と独立検収、最後の先行計画との対応を比べる。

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

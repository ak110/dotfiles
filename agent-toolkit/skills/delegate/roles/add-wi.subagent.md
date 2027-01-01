---
mode: delegate
model_type: chores
result_heads:
- "状態: drafted"
required_inputs:
- 投入する要求
- 引き継ぎ記録先
optional_inputs:
- 投入経路
writes_worktree: false
continuations:
- instruction: 保存開始
  required:
  - 要求識別子
  references: []
  condition: ''
skills:
- agent-toolkit:confirm-with-user
- agent-toolkit:delegate
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:report-to-user
- agent-toolkit:run-commands
- agent-basics:agent-document-standards
- agent-basics:bugfix
- agent-basics:design-standards
- agent-basics:fetch-sources
- agent-basics:reviewee-standards
- agent-basics:writing-standards
---

# WI投入担当タスク

後続担当が本文だけで着手できるWIを起草・保存する（成果物本体の実装は行わない）。

## 手順

1. `agent-toolkit:draft-wi`（不具合は`agent-basics:bugfix`も）に従い、渡された`確定済みの観測`を再利用しつつ対象と重複WIを調べて起草する。
   原文が反復・頻度・悪化に触れていれば、委譲元の原因判断も、経過を調べるまでは仮説として扱う。
   原稿を固める前に`agent-toolkit:draft-wi/references/review.md`「検収の問い」で、かなわないまま残る所（今調べられる範囲の先送り、同じ原因の残る箇所と追随先）、要らないのに足されている所（なくす案・単純にする案との比較）、既存との衝突・重複を点検する。
   規範を変える場合だけ`agent-basics:review-standards/SKILL.md`「レビューの中心と判断の初動」を読む。
2. 付随型では未保存のまま「起草の返却」を返して`保存開始`を待つ。
3. 専念型では、次の手順で`agent-toolkit:delegate/roles/wi-draft-review.parent.md`の`投入前レビュー`を通してから保存する。
   - 新規は`atk wi add --dry-run`、既存AWIの追記など`edit`で保存する原稿は`atk wi edit --dry-run`を保存時と同じ原稿・指定で実行する。
     先送り候補を調べ、調査の先送り、見出しや基点の不備を直してもう一度実行する。
     残す候補には理由を添え、最終の標準出力と標準エラーを保存したファイルの絶対パスをレビューの`dry-run出力`に渡す。
   - 既存UWIへの追加確認と連絡は`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」「保存前の送信前レビュー」に従い、`atk wi reply`で投稿する。
4. 専念型では、自分の担当にした既存項目は必ず戻して「保存の返却」を返す。

## 出力

起動時に届いた「返却形式の受け渡し」に従う。
各返却は入力された要求を重複なく1回ずつ載せ、続行できない区分と理由の2行は続行不能な要求にだけ置く。

### 起草の返却

調査と起草を終えたら、次の形式のみを返して終了する。

```text
状態: drafted
- 要求: <要求の識別子>
  原稿: <絶対パス。保存が要らなければ「なし」>
  不要と判断した理由: <前提の不成立・対応済み・取り下げなどの結論と根拠の所在。原稿があれば省く>
  既存WIの扱い: <既存のWIが全てを覆えば「再利用: <ファイル名>」、一部を覆えば「部分被覆: <ファイル名と覆う範囲>」。なければ省く>
  未決の点: <委譲元の判断を変えた提案と理由、原要求になく結果を変える条件。なければ省く>
  続行できない区分: <共通契約の区分>
  続行できない理由: <要求固有の不足と解除に必要な入力・判断>
```

この時点では既存のAWIを書き換えない。

### 保存の返却

検収後に指示された要求の保存を終えたら、次の形式のみを返す。

```text
状態: completed
- 要求: <要求の識別子>
  ファイル名: <投入結果が示すファイル名。既存のWIを使えばそのファイル名、保存しなければ「なし」と理由>
  既存WIの扱い: <起草の返却と同じ。起草の後に変わった時は根拠も書く。なければ省く>
  未決の点: <専念型で、委譲元の判断を変えて保存したことと理由、足した条件。なければ省く>
  続行できない区分: <共通契約の区分>
  続行できない理由: <保存できない要求固有の不足と解除に必要な入力・判断>
```

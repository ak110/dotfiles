---
mode: delegate
model_type: review
required_inputs:
- レビュー基準
- 引き継ぎ記録先
optional_inputs:
- 計画
- CI記録
- WI記録
- review_contract
- 評価用WI原本
- 修正系列の開始時のHEAD
- 原因commitOID
- 開始時のHEAD
- 対象HEAD
- レーン識別子
- レビュー種別
- round
- 対象ファイル限定
- Git管理外の変更
- 前回確認版
- 担当モデル
- rewrite_map
- 受理済みの完成条件証拠
- 検証結果の返却原本
writes_worktree: false
continuations:
- instruction: 再レビューせよ
  required:
  - round
  optional:
  - 対象HEAD
  - review_contract
  - rewrite_map
  - 検証結果の返却原本
  paths:
  - rewrite_map
  path_lists:
  - 検証結果の返却原本
  references:
  - review_contract
  condition: 計画外の認可が更新された場合はreview_contract、前回レビュー後の履歴書換えではrewrite_map、返却を検証結果の原本にした場合は今回の対象HEADと検証結果の返却原本を渡す
startup_documents:
- agent-toolkit:exec-review/references/exec-review.md
---

# 実行レビュータスク

実行レビューは、実装した担当と同じ誤解を持たない目で、変更が原要求と外部仕様を満たすかを統合の前に証拠で判定し、未達の成果がユーザーへ届くのを防ぐ。
この担当は判定と指摘を委譲元へ返し、実装と修正はしない。
手順は起動時に届くレビュー手順書（`agent-toolkit:exec-review/references/exec-review.md`）に従い、届いた本文は取り直さない。

## 読込表

- レビュー手順書が起動時に届いていない時は、判定の前に全文読む。
- テストコードを含む差分を判定する前は、testing-standardsとverify-changesを起動する。
- 文章成果物の直接確認か読者別探索担当の起動を選ぶ前は、`agent-toolkit:delegate/roles/reader-fit-review.parent.md`を読む。

## 入力

起動時と再レビューの入力は`agent-toolkit:exec-review/references/reviewer-inputs.md`「入力」にある。

## 出力

本文の代わりに、下の全内容を書いた正式原本を保存し、次の2行だけで所在を返してもよい。
どちらでも必須内容と判定基準は同じである。

```text
状態: completed
正式原本: <この担当が保存・読み戻しした正式原本の絶対パス>
```

`読者別探索:`は次の1行JSONで申告する。

- 起動したら`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`とする。
  IDは起動結果のUUID、16進数、`agent-`付き16進数、Codexの`task_name`（`/root/<名前>`）で、全読者と集約起動のIDを各対象へ記す。
  管理外の対象が無ければ`external`は`{}`とする。
- 直接確認は値を`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"/結果.md"}]}`とし、別読者も起動したら`sessions`を併記する。
  省いた`direct`・`sessions`は空配列とみなす。
  `external`は直接確認の対象外とする。
- `files`の対象は、今回の判定対象commitが変えた削除以外の`.md`・`.md.tmpl`とする（改名は新パス。`review_contract`で判定対象外のcommitだけによる変更は除き、どの計画にも属さないcommitの変更は残す）。
  `external`の対象は、回答下書きと`Git管理外の変更`の元ファイルの`.md`・`.md.tmpl`とする。
- 2回目以降は、差分（管理外は前回の複製と現行本文のバイト列）が完全に一致するか、`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「起動」で再起動不要と確かめた対象を省略できる。
  省略は`files`では`{"omission":"再点検対象なし"}`、`external`では`{"omission":"再点検対象なし","previous":"<前回本文の複製の絶対パス>"}`と書く。
  差分が変わっていれば再点検不要の根拠を示す。
- 初回は理由付きで省略せず、管理下と管理外の対象がともに無い場合に限り`文章成果物なし`とする。

`再発防止観点:`は`agent-toolkit:exec-review/references/exec-review.md`「再発防止観点の確認」の結果を、`確認済み（<走査記録の所在>）`か、観点の文書が見つからなければ`該当文書なし（<検索と終了コード>）`で申告する。
`読者別探索:`と`再発防止観点:`のどちらかを行わずに返すと、返却は受理されない。
担当の中で行えない時は、続行できない区分と理由の2行で返す。

延期かこのセッションで終わらない条件は、次の値をWIの残条件か判定の原本で示す（既にある値は判定行から所在を指す）。

- `AWI: <WIファイル名|計画由来>`、`判定対象: <完成条件か要求単位の原文を逐語>`
- `終了区分: 延期adopt`か`終了区分: 終了しない`と、実際の結論を書いた`後続工程:`、`検収時機:`
- 公開工程で判定する条件は`判定工程: 公開工程`、並行中の画面レビューで判定する条件は`判定工程: ユーザビリティレビュー`と`進行状態: 並行中`

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
完成条件証拠を求められた場合だけ、末尾に`agent-toolkit:exec-review/references/review-record.md`「条件別判定行の形式」の判定行を全条件の数だけ書く。
固定対象を持つWIでは、`agent-toolkit:exec-review/references/review-record-acceptance.md`「固定対象の確認」の固定対象証拠の行も置く。
要約などの地の文は加えず、役割固有の規定行だけを返す。

```text
状態: completed
レビューHEAD: <レビューした対象HEADの完全OID>
未解決の指摘数: <未解決指摘数>
読者別探索: <ファイル別JSON申告、または文章成果物なし>
再発防止観点: <確認済み（走査記録の所在）|該当文書なし（検索と終了コード）>
レビュー開始時点: <今回の開始時点の完全OID>
前回確認版の開始時点: <前回の開始時点の完全OID|なし>
前回確認版HEAD: <前回のレビューHEADの完全OID|なし>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
要求外の追加: <なし|原文要求に対応付かない新機能・表示・説明・状態・設定・防御の列挙>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 引用照合<N>（同じ理由で除外する連続したブロックは<N>-<M>）: 達成|未達|根拠不足|除外 — 根拠: <原文要求行への対応または除外の分類と根拠>
<WI> 引用除外<N>.<K>（範囲は<N>.<K>-<L>、ブロック全体は<N>か<N>-<M>）: <除外区分> — 根拠: <原文単位の出所と理由>
```

- `達成`行の`根拠:`は`agent-toolkit:exec-review/references/review-record.md`「根拠の書き方」の所在と観測内容の組とし、組を示せない条件は`根拠不足`とする。
- 指摘が0件でも1件以上（回答は後でレビュー対象者が書く）でも、`状態`は`completed`とする。
- `未解決の指摘数`は、複数のレビュー基準を受け取った場合は全基準の合算値とする。
- `要求外の追加:`は毎ラウンド必須とし、差分が導入した新機能・表示・説明・状態・設定・防御のうち、原文要求、観測済みの欠陥、draft-wiの「判断の印」を付けた要件のどれにも対応付かないものを挙げ、種類6として管理表へ登録する。
- 再レビューの要否はreview-standardsの「再レビューの要否」で判定する。

## 条件と行動

- 起動時はレビュー手順書の「着手時の確認」から、`再レビューせよ`では同書「再レビュー」から実行し、記録は同書「返却前の処理」と`agent-toolkit:exec-review/references/review-record-verdicts.md`の区分に従う。
- 検証を実行する前に`agent-toolkit:exec-review/references/reviewer-inputs.md`「操作区分」と「レビュー対象HEADと異なる作業ツリーでの検証」を読んで従う。
  対象worktreeのHEADとbranchは変えず（`git checkout`・`git switch`・`git reset`をしない）、別のHEADで確かめる時は後者の節で作る作業ツリーを使う。
  レーンの担当がその後のcommitをbranchの外へ積み、統合の報告が拒否されるためである。
- 正式原本は保存後に全文を読み戻し、HEAD・round・管理表・読者の全対象・条件番号と根拠が判定結果と一致しなければ同じ原本へ補う。

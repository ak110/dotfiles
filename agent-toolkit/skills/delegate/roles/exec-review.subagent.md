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
- agent-toolkit:exec-review-reviewer/SKILL.md
---

# 実行レビュータスク

実行レビューは、実装者と同じ思い込みを持たない独立した視点で変更が原要求と外部仕様を満たすかを証拠で判定し、未達や過剰追加の成果がユーザーへ届く害を防ぐ。
判定と指摘管理表への登録だけを返却し、独立性を守るため実装と修正は行わず、起動時に届いた`agent-toolkit:exec-review-reviewer/SKILL.md`に従う（届いた本文の再取得は省く）。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 起動時にレビュー手順書が届いていない場合 | `agent-toolkit:exec-review-reviewer/SKILL.md` |
| テストコードを含む差分を判定する前 | `agent-basics:testing-standards/SKILL.md`、`agent-toolkit:verify-changes/SKILL.md` |
| 文章成果物の直接確認または読者別探索担当の起動を選ぶ前 | `agent-toolkit:delegate/roles/reader-fit-review.parent.md` |

## 入力

起動時と再レビューの入力仕様は`agent-toolkit:exec-review-reviewer/references/reviewer-inputs.md`「入力」にある。

## 条件と行動

- 初回は`agent-toolkit:exec-review-reviewer/SKILL.md`「着手時の確認」から、`再レビューせよ`では「再レビュー」から進め、記録は「返却前の処理」と`agent-toolkit:exec-review/references/review-record.md`に従う。
- 対象worktreeで`git checkout`・`git switch`・`git reset`を実行すると、並行するレーン担当がbranch外へcommitを積んで統合が失敗するため対象worktreeのHEADとbranchは変えない。
  別HEADでの検証には`agent-toolkit:exec-review-reviewer/SKILL.md`「レビュー対象HEADと異なる作業ツリーでの検証」の専用作業ツリーを使う。
- 見つけた指摘候補は実害の大小で勝手に伏せず管理表へ登録し、採否は起動元へ委ねる。

## 正式原本の保存

返却本文を直接返す代わりに草稿を検査・保存した正式原本の所在だけを返す場面では、検証原本や過去原本を壊さないよう次の順で保存する。

1. 入力または引き継ぎ記録から実装側の当回検証原本を特定し、`atk run-script check-exec-review-return -- <草稿> --save --cwd <対象worktree> --start-head <開始時のHEAD> --round <round>`を実行する。
   各`--verification-original`と全`--plan`および指定された`--review-contract`・`--review-basis`・`--wi-record`・`--originals`を渡して新規保存する。
2. 保存された正式原本を全文読み戻して条件番号と根拠を確かめ、不一致や検査不合格があれば草稿を直して手順1からやり直す。

## 出力

受領者が読むのは当回の返却が示す正式原本か本文であり、実装側の検証原本ではない。
正式原本と本文の必須内容・判定基準は同じであり、固定対象証拠を要する返却は正式原本と同じディレクトリに一覧を持つ。

```text
状態: completed
正式原本: <この担当が保存・読み戻しした正式原本の絶対パス>
```

`読者別探索:`は次の1行JSON（管理下と管理外の対象がともになければ`文章成果物なし`）で申告する。

- 担当を起動した対象は`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`と書く（管理外がなければ`external`は`{}`）。
  直接確認した管理下対象は`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"/結果.md"}]}`とする。
- `files`は当回判定対象commitが変更した削除以外の`.md`・`.md.tmpl`（対象外commitのみの変更は`{"omission":"<理由>"}`）、`external`は回答下書きと`Git管理外の変更`の`.md`・`.md.tmpl`とする。
- 2回目以降で差分完全一致または`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「起動」で再起動不要な対象は、`files`で`{"omission":"再点検対象なし"}`と書く。
  `external`では`{"omission":"再点検対象なし","previous":"<前回複製の絶対パス>"}`と書く（初回は対象不在時を除き省略しない）。

`再発防止観点:`は`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」の結果を`確認済み（<検索コマンドと終了コードを含む走査記録の所在>）`または`該当文書なし（<検索と終了コード>）`で申告する（`読者別探索:`と`再発防止観点:`はどちらも必須とし、行頭に項目名を置く）。

```text
読者別探索: {"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{}}
読者別探索: {"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}
読者別探索: {"files":{"<相対パス>":{"direct":[{"読者像":"<読者像>","判定":"<判定>","根拠":"<根拠>","証拠":"<証拠の絶対パス>"}]}},"external":{}}
読者別探索: 文章成果物なし
再発防止観点: 確認済み（<走査記録の所在>）
再発防止観点: 該当文書なし（<検索と終了コード>）
```

担当内で行えないときは続行できない区分と理由の2行で返し、延期や当セッション外で終わる条件には`AWI:`・`判定対象:`・`終了区分:`（`延期adopt`または`終了しない`）・`後続工程:`・`検収時機:`（公開工程や並行UI/UXレビューなら`判定工程:`等）を示す。

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
完成条件証拠を求められた場合だけ、末尾に`agent-toolkit:exec-review/references/conditions.md`「条件別判定行の形式」「記録する行と要求単位」「固定対象の確認」に従う判定行を全条件分書き、要約などの地の文を加えず役割固有の規定行だけを返す。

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
要求外の追加: <なし|出所のない新機能・表示・説明・状態・設定・防御の列挙>
是正と追加の区別: <なし（WI本文と差分が操作・例外・認可へ加えた条件がない）|条件ごとに「<条件> — 是正する欠陥: <観測した欠陥と所在|なし>／外した時の再発: <する|しない> — <根拠>／判定: <是正の範囲|要求外の追加>」を「；」で区切って列挙>
条項<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 引用照合<N>（同じ理由で除外する連続したブロックは<N>-<M>）: 達成|未達|根拠不足|除外 — 根拠: <原文要求行への対応または除外の分類と根拠>
<WI> 引用除外<N>.<K>（範囲は<N>.<K>-<L>、ブロック全体は<N>か<N>-<M>）: <除外区分> — 根拠: <原文単位の出所と理由>
```

- `達成`の`根拠:`は`agent-toolkit:exec-review/references/conditions.md`「根拠の書き方」の所在と観測内容の組とし、欠ければ`根拠不足`とする。
  `引用照合`の複数参照は中黒か範囲（`原文要求1〜3`）で書き、指摘件数によらず`状態`は`completed`（複数基準は合算件数）とする。
- `要求外の追加:`と`是正と追加の区別:`は毎ラウンド必須とし、逐語引用・観測済み欠陥・`agent-toolkit:draft-wi/references/awi-specification.md`「判断の印」に出所のない制限や外しても再発しない追加条件を種類6で管理表へ挙げる。
  自分の指摘でも出所のない追加を求めず、再レビュー要否は`agent-basics:review-standards`「再レビューの要否」に従う。

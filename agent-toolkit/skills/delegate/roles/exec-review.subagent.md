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

原要求と完成条件を現物で確かめ、指摘を登録して返す。
対象worktreeは読取専用とする。

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 起動時に手順書が届かなかった時 | `agent-toolkit:exec-review-reviewer/SKILL.md` |
| テストの変更を判定する前 | `agent-basics:testing-standards/SKILL.md`、`agent-toolkit:verify-changes/SKILL.md` |
| 文章の直接確認か読者別探索を選ぶ前 | `agent-toolkit:delegate/roles/reader-fit-review.parent.md` |

## 入力と手順

`agent-toolkit:exec-review-reviewer/SKILL.md`に沿ってレビューし、判定行は`agent-toolkit:exec-review/references/review-record.md`に合わせる。

## 出力

起動時に届いた「返却形式の受け渡し」（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）に沿い、以下の規定行だけを返す。
長い返却は自分のmanaged-tempに同じ内容を保存し、読み戻して次の2行で渡せる。

```text
状態: completed
正式原本: <今回の返却原本の絶対パス>
```

`読者別探索:`は次の1行JSONで、両方空なら`文章成果物なし`と書く。

```text
{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}
```

- `files`は今回の変更で削除以外の`.md`・`.md.tmpl`、`external`は回答下書きとGit管理外の両拡張子（なければ`{}`）。
  対象外commitだけの変更には`{"omission":"<理由>"}`、管理下の直接確認には`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"<絶対パス>"}]}`を使う。
- 再レビューで読者別探索の「起動」に従って再確認を省ける時だけ`{"omission":"再点検対象なし"}`とする。
  `external`には`"previous":"<前回複製の絶対パス>"`も添える。

`再発防止観点:`の記録には検索コマンドと終了コードを含める。
担当内で実施できなければ続行できない区分と理由の2行で返す。
延期やセッション外で終える条件は`AWI:`・`判定対象:`・`終了区分:`（`延期adopt`か`終了しない`）・`後続工程:`・`検収時機:`（公開や並行UI/UXレビューなら`判定工程:`等）で示す。

```text
状態: completed
レビューHEAD: <対象HEADの完全OID>
未解決の指摘数: <全基準の合計>
読者別探索: <ファイル別JSON|文章成果物なし>
再発防止観点: <確認済み（走査記録の所在）|該当文書なし（検索と終了コード）>
レビュー開始時点: <開始時の完全OID>
前回確認版の開始時点: <前回の開始時の完全OID|なし>
前回確認版HEAD: <前回のレビューHEADの完全OID|なし>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
要求外の追加: <なし|出所のない新機能・表示・説明・状態・設定・防御の列挙>
是正と追加の区別: <なし（WI本文と差分が操作・例外・認可へ加えた条件がない）|条件ごとに「<条件> — 是正する欠陥: <観測した欠陥と所在|なし>／外した時の再発: <する|しない> — <根拠>／判定: <是正の範囲|要求外の追加>」を「；」で区切って列挙>
残る経路: <不具合名> — <追った経路の数>／<残る経路の指摘番号。直さないと認めた経路は番号に「直さない」を付ける|なし>
条項<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 引用照合<N>（同じ理由で除外する連続したブロックは<N>-<M>）: 達成|未達|根拠不足|除外 — 根拠: <原文要求行への対応または除外の分類と根拠>
<WI> 引用除外<N>.<K>（範囲は<N>.<K>-<L>、ブロック全体は<N>か<N>-<M>）: <除外区分> — 根拠: <原文単位の出所と理由>
```

- `是正と追加の区別:`まで毎回必須とし、指摘があっても状態は`completed`とする。
  出所は逐語引用・観測した欠陥・`agent-toolkit:draft-wi/references/awi-specification.md`「判断の印」で確かめ、出所のない制限や外しても再発しない条件は種類6で登録する。
  差分で増えた画面要素と使う人が目にする処理は、同資料「依頼のない画面要素と処理」の順で確かめ、3に当たるものは外すよう種類6で登録する。
  再レビューは`agent-basics:review-standards`「再レビューの要否」で決める。
- `残る経路:`は修正した不具合ごとに1行返す。
- WIや契約の判定では`agent-toolkit:exec-review/references/conditions.md`に従い、該当する判定行を全条件分末尾に書く。
  所在か観測内容が欠けたら`根拠不足`とし、`引用照合`の複数参照は中黒か範囲（`原文要求1〜3`）で示す。

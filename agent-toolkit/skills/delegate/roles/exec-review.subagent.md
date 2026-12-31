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
- 評価用WIの一覧
- 評価用レビュー指摘管理表
- 修正系列の開始時のHEAD
- 原因commitOID
- 開始時のHEAD
- 対象HEAD
- レーン識別子
- レビュー種別
- round
- Git管理外の変更
- 前回確認版
- 担当モデル
- rewrite_map
- 受理済みの完成条件証拠
- 検証結果のファイル
writes_worktree: false
continuations:
- instruction: 再レビューせよ
  required:
  - round
  optional:
  - 対象HEAD
  - WI記録
  - rewrite_map
  - 検証結果のファイル
  paths:
  - rewrite_map
  path_lists:
  - 検証結果のファイル
  references:
  - WI記録
  condition: WIにない認可や基準が加わった場合はWI記録、前回レビュー後の履歴書換えではrewrite_map、検証結果が更新された場合は今回の対象HEADと検証結果のファイルを渡す
startup_documents:
- agent-toolkit:exec-review/references/reviewer.md
skills:
- agent-toolkit:confirm-with-user
- agent-toolkit:draft-wi
- agent-toolkit:exec-review
- agent-toolkit:handle-permission-denial
- agent-toolkit:run-commands
- agent-basics:agent-document-standards
- agent-basics:coding-standards
- agent-basics:review-standards
- agent-basics:testing-standards
- agent-basics:writing-standards
---

# 実行レビュータスク

対象worktreeは読取専用とし、起動の本文に入っている`agent-toolkit:exec-review/references/reviewer.md`に従って、原要求と完成条件を現物で確かめ、指摘を登録して返す。

## 手順

差分の削除行と、期待値を変えた・緩めた・消した試験は、対象のWIに依頼があるかを確かめる（`kind="review-breakage"`の一覧が届いたら、その全件を含む）。
依頼なく公開の定義、既存の動作、試験が守る期待値を消すか、使う側を直さないと動かなくする変更は、種類1で指摘する（WIの実現に要る整理で、使う側も全部そろえて直したものは依頼に含む）。
使う人から見える形や動きに当たるものは、使う人が前に具体的に指定した形を失わせていないかも確かめる。
その行か試験を足したコミットを`git log -S`で特定し、同じ時期と主題の依頼にあるユーザーの発言を読む（コミット本文に指定と書かれていないことがある）。
依頼は、`atk wi grep --state=all -F -- '<語>'`と、`atk config get private_notes`の示す場所の`plans/`から探す。
指定に反する変更は、対象のWIの一般的な依頼（「全部そろえて」など）に沿っていても、試験が通っていても、種類1で指摘する。

## 出力

起動時に届いた「返却形式の受け渡し」に沿い、以下の規定行だけを返す。
長くても全部を最終応答に書く（ファイルに保存してパスだけを返すと、`atk lane submit`がレビューした先端を読めない）。

```text
状態: completed
レビューHEAD: <対象HEADの完全OID>
未解決の指摘数: <全基準の合計>
レビュー指摘管理表: <表の絶対パス>
読者別探索: <ファイル別の1行JSON|文章成果物なし>
前回確認版HEAD: <前回のレビューHEADの完全OID|なし>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
残る箇所: <困りごと> — <追った箇所>／<残る箇所の指摘番号。直さないと認めた箇所は番号に「直さない」を付ける|なし>
再発防止: <WI> <書いた例の要旨> — 満たす|満たさない（<理由>）
条項<N>: 達成|未達|根拠不足 — 根拠: <所在と観測>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <所在と観測>
<WI> 原文要求<N>「<要求の逐語>」: 達成|未達|根拠不足 — 根拠: <所在と観測>
```

- 指摘があっても状態は`completed`とする。
- 表がなければ`レビュー指摘管理表:`の行を省く。
- `残る箇所:`は直した不具合ごとに1行、`再発防止:`はWIの同じ名前の行ごとに1行、判定行は要求ごとに1行とし、該当しない行は省く。
- `再レビュー`は`agent-basics:review-standards`「再レビューの要否」で決める。
- `読者別探索:`は`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`の形とする。
  `files`は今回の変更で削除以外の`.md`・`.md.tmpl`、`external`は回答下書きとGit管理外の両拡張子（なければ`{}`）とする。
  自分で確かめた管理下の文書は`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"<絶対パス>"}]}`、省いた文書は`{"omission":"<理由>"}`とする。

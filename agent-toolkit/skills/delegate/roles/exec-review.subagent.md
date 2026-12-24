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
- 評価用WIの一覧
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
- 検証結果のファイル
writes_worktree: false
continuations:
- instruction: 再レビューせよ
  required:
  - round
  optional:
  - 対象HEAD
  - review_contract
  - rewrite_map
  - 検証結果のファイル
  paths:
  - rewrite_map
  path_lists:
  - 検証結果のファイル
  references:
  - review_contract
  condition: 計画外の認可が更新された場合はreview_contract、前回レビュー後の履歴書換えではrewrite_map、実装か修正の担当の返却を検証結果として使う場合は今回の対象HEADと検証結果のファイルを渡す
startup_documents:
- agent-toolkit:exec-review/references/reviewer.md
---

# 実行レビュータスク

原要求と完成条件を現物で確かめ、指摘を登録して返す。
対象worktreeは読取専用とする。

## 手順

起動の本文に入っている`agent-toolkit:exec-review/references/reviewer.md`に従う。
テストの変更を判定する前は`agent-basics:testing-standards/SKILL.md`も読む。

差分の削除行と、期待値を変えた・緩めた・消した試験のうち、使う人から見える形や動きに当たるものは、使う人が前に具体的に指定した形を失わせていないかを確かめる。
その行か試験を足したcommitを`git log -S`で特定し、同じ時期と主題の依頼にあるユーザーの発言を読む（commit本文に指定と書かれていないことがある）。
依頼は、`atk wi grep --state=all -F -- '<語>'`と、`atk config get private_notes`の示す場所の`plans/`から探す。
指定に反する変更は、対象のWIの一般的な依頼（「全部そろえて」など）に沿っていても、試験が通っていても、種類1で指摘する。

## 出力

起動時に届いた「返却形式の受け渡し」に沿い、以下の規定行だけを返す。
長い返却は自分のmanaged-tempに同じ内容を保存し、読み戻して次の2行で渡せる。

```text
状態: completed
レビュー結果のファイル: <今回の返却の全文を保存したファイルの絶対パス>
```

```text
状態: completed
レビューHEAD: <対象HEADの完全OID>
未解決の指摘数: <全基準の合計>
読者別探索: <ファイル別の1行JSON|文章成果物なし>
前回確認版HEAD: <前回のレビューHEADの完全OID|なし>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
残る経路: <困りごと> — <追った経路>／<残る経路の指摘番号。直さないと認めた経路は番号に「直さない」を付ける|なし>
条項<N>: 達成|未達|根拠不足 — 根拠: <所在と観測>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <所在と観測>
<WI> 原文要求<N>「<要求の逐語>」: 達成|未達|根拠不足 — 根拠: <所在と観測>
```

- 指摘があっても状態は`completed`とする。
- `残る経路:`は直した不具合ごとに1行、判定行は要求ごとに1行とし、該当しない行は省く。
- 再レビューは`agent-basics:review-standards`「再レビューの要否」で決める。
- `読者別探索:`は`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`の形とする。
  `files`は今回の変更で削除以外の`.md`・`.md.tmpl`、`external`は回答下書きとGit管理外の両拡張子（なければ`{}`）とする。
  自分で確かめた管理下の文書は`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"<絶対パス>"}]}`、省いた文書は`{"omission":"<理由>"}`とする。

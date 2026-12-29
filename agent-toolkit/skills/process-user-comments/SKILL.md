---
name: process-user-comments
argument-hint: "[入力]"
description: >
  ユーザーが`/atk-mode process-user-comments [入力]`か`/process-user-comments`で名指しした時や、
  未処理AWIのユーザーコメントを本文へ反映するよう頼んだ時に使う。
---

# AWIのユーザーコメント反映

## 目的

未処理AWI（`inbox`または`hold`）に追記された`## ユーザーコメント`を漏れなく読み取り、要件変更・補足・取り下げを本文および状態へ正確に反映する。

## 主な手順

1. **対象の抽出と確保**: `atk wi list --target-repo all --type awi --state inbox --state hold --user-comment yes --pull`で対象を抽出する（範囲指定時はその範囲のみ）。
   対象リポジトリの`pyproject.toml`に`[tool.agent-toolkit.merge-queue]`があり、`merge_branch`を持つ`inbox`の項目（マージキューで待つ変更）は、今回は外して報告に書く。
   コメントが残る間はマージキューの担当が取り込まずに`merge_branch`を外して戻すので、戻った後に反映する（先に反映すると、反映前の変更が取り込まれて採用済みになる）。
   ほかの`inbox`の項目は`atk wi start-processing --target-repo <リポジトリ> <ファイル名>...`で自分の担当にし（`hold`の項目は着手せずに直す）、`atk wi show --pull --target-repo <リポジトリ> <ファイル名>`で全文を読む。
2. **本文への統合または取り下げ**: コメントもユーザーの発話なので、反映の前に`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」に従う。
   是正なら`agent-basics:bugfix/SKILL.md`「記録」に従って本文へ入れる。
   コメントが中止・不要化を指示していれば`atk wi reject --target-repo <リポジトリ> <ファイル名> --note-file <理由絶対パス>`で終える。
   仕様変更や補足であれば本文と完成条件を更新し、`atk wi edit --target-repo <リポジトリ> <ファイル名> --body-file <原稿絶対パス> --move-user-comment <保存コメント絶対パス>`で本文保存とコメント節移動を同時に行う。
   `merge_branch`を持つ項目で、コメントにより作る変更が変わる時は、反映前の変更が取り込まれないよう、原稿の先頭のfrontmatterに`merge_branch: ""`と書いて指定を外し、元のブランチの名前を本文に残す。
3. **状態の復元**: 本文を更新した後も`processing`の項目を、`agent-toolkit:manage-wi/SKILL.md`「主な手順」の「着手と解放」に従って戻す。
   `hold`の項目は、ユーザーが解除を指示した時だけ`atk wi unhold --user-instruction`で戻す。

## 注意点

- 他担当が処理中で`start-processing`に失敗した項目は無理に奪わず除外して報告し、残りの項目を処理する。

対話では新しい目的ごとに`agent-toolkit:intake-request`で方針を示して返事を待ち、コメントとユーザーの回答を`## ユーザー発言の逐語引用`へ移す。

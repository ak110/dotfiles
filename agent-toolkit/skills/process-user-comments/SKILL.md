---
name: process-user-comments
argument-hint: "[入力]"
description: >
  ユーザーが`/atk-mode process-user-comments [入力]`か`/process-user-comments`で名指しした時や、
  未処理AWIのユーザーコメントを本文へ反映するよう頼んだ時に使う。
---

# ユーザーコメント付きAWIの整理

未処理AWIの`## ユーザーコメント`を協調モードの対話で確定し、後続の処理担当が再質問なしに着手できる本文へ移して保存する手順を示す（未起動なら先に`agent-toolkit:atk-mode`を起動する）。
無認可のコード変更を防ぐため、成果物はWI更新・新規分割登録・押さえと戻し・明示取り下げ項目の不採用だけに限定し、`agent-toolkit:add-awi-by-user/SKILL.md`「セッション境界」を適用する。

## 手順

1. **対象の読取抽出**: `atk wi list --target-repo all --type awi --state inbox --state hold --user-comment yes --pull`で対象を抽出する（ファイル名やリポジトリ指定時はその範囲に限定し、0件なら報告して終える）。
   他セッションと競合しないよう`processing`項目は変更せず、`--state processing`で別途抽出して件数とファイル名だけ報告する。
   別リポジトリ項目の取りこぼしを防ぐため、ファイル名と`target_repo`を作業契約へ対応付けて記録し、以後の全`atk wi`操作に`--target-repo <リポジトリ>`を明示する。
2. **作業契約作成**: 抽出対象の全リポジトリを投入先として`agent-toolkit:add-awi-by-user`手順1で作業契約を作る。
3. **調査前の押さえ**: 古い本文での並行着手を防ぐため、抽出した`inbox`項目をリポジトリごとに`atk wi start-processing --target-repo <リポジトリ> <ファイル名>...`で押さえる（失敗項目は他担当着手済みとして除外・報告し、残りを個別に押さえ直す）。
   元から`hold`の項目はユーザーの保留意図を守るため着手せず保留のまま扱い、本作業が押さえた項目と区別して記録する。
4. **方針の事前確認**: `atk wi show --pull --target-repo <リポジトリ> <ファイル名>`で全文を読む。
   `agent-toolkit:draft-wi/references/wi-provenance.md`「ユーザー専用の記入欄と是正要求」と`agent-toolkit:interpret-user-input/references/resolve-user-input.md`「方針の候補の取り込み」および`agent-toolkit:intake-request`で方針を組む。
   コメント中の処理担当宛て質問にはこの対話で回答し、対象ファイル名と決めた方針を通常の本文で示して`intake-request`手順7の事前確認の返事を受けてから起草へ進む（ユーザー固有質問はファイル名を添えて横断集約できる）。
5. **本文の改訂起草**: `agent-toolkit:add-awi-by-user`「起草と保存」3に従い更新原稿を作る。
   - コメント全行と対話回答を`## ユーザー指摘の逐語引用`へ移し、エージェント回答は混ぜずに`## 調査結果と判断根拠`へ書き、確定要求を通常AWI各節へ反映して旧記述を消す。
   - 分割が要る場合は新規AWIを同手順で投入して元項目を残要求へ書き直す。
     明示取り下げ項目は`atk wi reject --target-repo <リポジトリ> <ファイル名> --note-file <理由絶対パス>`で終える。
     回答済みUWIは`agent-toolkit:manage-wi/references/records.md`「明示的に終了する前の保存判定」に従う。
6. **コメント移動付き保存**: 手順4で読んだコメント本文をmanaged-tempへ保存する。
   `atk wi edit --target-repo <リポジトリ> <ファイル名> --body-file <原稿絶対パス> --move-user-comment <保存コメント絶対パス>`で保存とコメント節削除を同時に行う（失敗項目があっても他項目は続ける）。
   整理中にコメントが変化して保存拒否された場合は最新`--section ユーザーコメント`を読み直して手順4へ戻る。
   コメント全行がユーザーにより消されていた場合は誤上書きを防ぐため整理原稿を保存せず最新本文を保ち、取り下げ意図の確認が要る時だけ対話で確認する（本文修正時は`--move-user-comment`なしで保存する）。
7. **保存検収と終状態確定**:
   - 保存成功かつ本作業が押さえた項目は`atk wi return-to-inbox --target-repo <リポジトリ> <ファイル名>`で戻し、元から`hold`の項目は保留を保って更新報告する。
   - 回答待ちが残る項目は事前承認型UWIを依存に追加してから戻し、未保存のまま終えた項目は整理前本文のまま本作業押さえ分だけ戻す（`hold`は維持し、`reject`済みと手順3除外分はそのまま保つ）。
8. **完了前確認**: `agent-toolkit:add-awi-by-user`「起草と保存」4で全発話反映を確かめて終える。

## 中止と後始末

中止時は保存済み更新を戻さずに報告へ挙げ、本作業が押さえて現在も`processing`にある項目だけを`atk wi return-to-inbox --target-repo <リポジトリ> <ファイル名>...`で戻す（終了済みと元からの`hold`はそのまま保つ）。

## 返す報告に含める項目

項目ごとのファイル名と処置（更新・分割追加AWI・不採用・変更なし）、保留維持項目、対象外`processing`項目、AWI本文外の判断。

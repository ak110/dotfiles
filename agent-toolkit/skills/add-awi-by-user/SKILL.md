---
name: add-awi-by-user
argument-hint: "[入力]"
description: >
  対話で変更の要望や不具合の指摘を受けた時（急ぐ時などは`implement`）や、`/atk-mode add-awi-by-user [入力]`か`/add-awi-by-user`で名指しした時に、
  要求を後続の自律処理が着手できるAWIとして起草・検収・保存する。
---

# AWI投入

## 目的

ユーザーの要望や不具合指摘を、後続の自律処理（`process-wi`・`process-loop`）が追加質問なしに着手できる自己完結したAWIとして起草・独立検収・保存する。

## 主な手順

1. **一時押さえと方針の事前確認**:
   - 既存AWIの更新・懸念時は並行着手防止のため先に`atk wi start-processing`で一時押さえする（保存後は必ず`atk wi return-to-inbox`で戻し、`hold`の項目は押さえずに直し、保留を保つ）。
   - 宛先ブランチの完全OIDを基点に現物と既存WIを調査し、`agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」に従い、必要な時だけ方針を事前確認する。
2. **起草・独立検収・保存**:
   - `agent-toolkit:draft-wi`に従い粒度を自律決定して原稿を作成し（不具合は`agent-basics:bugfix`で原因と再発防止を整理）、`agent-toolkit:delegate/roles/wi-draft-review.parent.md`の独立検収を通す。
   - 合格後に`atk wi add`または`atk wi edit`で保存し、起動以降の全発話が漏れなく反映または回答されていることを確かめて報告する。

### 起草の調査と判断の共通定義

上記の方針調査・起草・検収の流れは、`implement`での起草と、ユーザー原文AWIの詳細化でも共通に使う。
独立検収の要否は`agent-toolkit:draft-wi/SKILL.md`「直接起草と独立した検収の選択」で決める。
自律モードのレーン担当が詳細化する場合は対話確認の代わりに方針根拠を`## 調査結果と判断根拠`へ記し、未決の顧客決定事項だけを通知またはUWI（方針確認の対象のAWIの方針確認を含む）で確認する。

## 注意点

### 起草中の発話と指摘

追加の発話は`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」で扱い、原稿レビューの指摘は`agent-basics:reviewee-standards`で採否を決める。
経緯を継ぎ足さず、本文を現在の結論へ書き直して、必要なら再検収を通す。

### セッション境界

この作業は起票専用であり、対象リポジトリの実装ファイルを恒久変更しない（「修正して」も原稿修正として扱う）。
一時検証ファイルの回収や、即時伝達が必要な場面での`atk wi process-loop tell`送信は実行してよい。

AWIの反映までに要望を先に満たせるなら、認可された範囲の`atk config`による設定変更も組み合わせる。
要望がいつかなう見込みか、それまでに何を手当てし、何が変わったかを伝える。

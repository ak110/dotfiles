---
name: manage-wi
user-invocable: false
description: >
  WIを取得・押さえ・待たせる・移管・終了する時、状態と依存を確かめる時、回答済みUWIを扱う時に使う。
---

# WIの状態遷移と本文取得

## 目的

WIの所有押さえ・待機・回答取り込み・終了を`atk wi`経由で一貫して管理し、並行作業の競合やprivate-notes破損を防ぐ。
待ちとfrontmatterの詳細は`agent-toolkit:manage-wi/references/wi-fields.md`を参照する。
UWI回答処理は`agent-toolkit:manage-wi/references/records.md`と`agent-toolkit:manage-wi/references/answer-transitions.md`を参照する。

## 主な手順

- **押さえと解放**: 着手・本文更新・マージ用更新時は`atk wi start-processing`（新規は`atk wi add --start-processing`）で所有を押さえ、中断や待機設定後は`atk wi return-to-inbox`で戻す。
  レーンへの割り当てでは`atk lane create`が着手し、担当が`atk wi start-processing`で所有を引き継ぐ。
  操作した会話が所有するWIのうち、準備失敗では今回着手した分、`--wi`の縮小では除外分、`atk lane delete`の`--discard`か`--force`では未処置分を`inbox`へ戻す。
  ただし、frontmatterの`observation`が`resume: observe`の`processing`のWI（2026年12月23日までの形の観測待ち）は戻さない。
  ユーザーの保留（`hold`）はユーザー明示指示時の`--user-instruction`を除きエージェント側で設定・解除しない。
- **承認型UWIと元項目**:
  - 事後承認型UWIは元項目を留めずに終了させる（肯定単独回答は自動`adopted`、是正回答はそのUWI自体を作業要求として処理する）。
  - 事前承認型UWIは`atk wi set-dependencies <元項目> --add <UWI>`と再開条件の追記を両方保存してから元項目を`return-to-inbox`する。
- **回答後の状態遷移**: UWI回答の取り込み・方針保存判定（`--answer-dispositions`）・元項目再開は`agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」に従う。
  `atk run-skill`の再実行時の引き取りも同資料「`atk run-skill`の過去の実行のUWI」に従う。
- **終了と統合引き継ぎ**: 起草・更新・終了のどの時点でも、ユーザーが決めた要求を縮小・不採用にする前に、原文との差、技術的理由、代替案を示して対話かUWIで明示承認を得る。
  手段・数値目標・改善の取り組みの変更と終了（`agent-toolkit:confirm-with-user/SKILL.md`「要件と技術判断を分ける」）は、ここでの要求の縮小・不採用・取りやめに当たらず、同節の記録を残して進める。
  別のWIに分けるときは、元のWIから外す前に引き継ぎ先の実在を確かめる。
  - 採用する範囲に事前承認が必要なら、承認を待つ間は閉じず、上の手順で元の項目を`inbox`に戻す。
  - 独立して引き継げる残りは、エージェントが進められるなら後続AWIに、ユーザーの判断や操作が要るなら質問か操作依頼のUWIにする。
    既定で無効の機能を加えた時は、有効にする条件と担当を後続AWIに残す。
  - 要求を満たしたAWIは`atk wi adopt`（`WI:`trailerで見つからない実装commitだけを`--commit`で指す）で閉じる。
    部分採用では採用範囲、実施しない範囲と理由を記し、残る要求ごとに引き継ぎ先か取りやめへの明示承認を確かめてから閉じる。
    処理結果のメモや報告用UWIへの記載だけでは引き継げない。
  - 調査・検討の依頼は、結論（「変更しない」「見送る」を含む）を出した時点で要求を満たしたものとして採用で閉じる。
    それ以外のユーザーの要求を含むWIは、全要求の不採用が承認済みで確定した場合だけ`atk wi reject`で閉じる。
    ユーザーの要求がないWI（選定で基準に当たらなかったツールのWIなど）は、承認を待たず、理由を書いて閉じる。
  別AWIへ統合した元項目は統合先を`depends_on`に置いて完了後に`rm`（未参照時）または`adopt`する。

## 注意点

### 対象リポジトリとprivate-notesの区別

対象リポジトリとWI/計画を保管するprivate-notesリポジトリを混同しない。
競合や履歴破損を防ぐため、private-notesの読み書きは直接編集や手作業Git操作をせず`atk wi`・`atk wi-processing-lists`経由で実行する（未push時は`atk wi commit`で同期する）。
WI本文を更新する時は`agent-toolkit:draft-wi/SKILL.md`に従い現行結論だけを簡潔に保ち、時系列の作業履歴を追記して肥大化させない。

別のセッションが所有する`processing`のAWI・UWIは、本文を置き換えない。
AWIの要求を変えるときは、新しい項目として投入するか、所有者の状態によらず自分で`--append`で追記する。
古いマージ指定を外すために追記原稿のfrontmatterに`merge_branch: ""`を書くのは、所有者の終了か停止を確かめた時だけとする。
稼働中か判定できない時と稼働中は、指定を変えず、AWIへの追記で伝える。
スレッド形式のUWIへの追記はユーザーへの返信になるため、UWIの内部連絡は所有者かオーケストレーターへ直接送る。
`atk wi adopt`・`reject`・`return-to-inbox`・`hold`がリース不一致で拒否されたら、`atk wi list`で現在の所有者を調べる。
`other_host`なら所有者のホストで判定する。
所有者が稼働中なら、ユーザーが閉じると決めていても`--force-lease`を使わず、所有者に決定を伝える（AWIは`--append`、UWIは直接連絡）。
終了・停止やコマンドの誤動作を確かめて回復が必要なら、個別指定に`--force-lease <理由>`を付けて自分で進め、理由と不具合を報告・AWIに残す（`--all`とは併用しない）。
所有者のホストでも`unknown`なら、ユーザーがそのWIを閉じると決めている場合だけ、`--force-lease`の理由に決定の所在を書いて自分で閉じる。
それ以外の判定不能時はAWIに限って追記で残し、所有者かオーケストレーターへ照会する。

---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザーか`atk run-skill`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律モードで進める。
---

# AWIの自律処理

## 目的

対象リポジトリ（`single-lane`は1レーン直列、`all-repos`は登録済み全リポジトリ横断）のAWIを選定工程・レーン工程・公開工程の3工程にわたり実装・独立検収・統合・公開まで滞りなく進め、検証済みの変更を公開先へ届ける。
レーン担当の手順は`agent-toolkit:process-wi/references/lane.md`にある。
公開担当の場所へ渡し終えたレーン（`引き渡し完了`）の受領、マージ用AWIの取り込み、まれなWIの終了区分は`agent-toolkit:process-wi/references/integration.md`にある。
`lane-run`の下調べと実装の手順は`agent-toolkit:process-wi/references/lane-run/reader.md`と`agent-toolkit:process-wi/references/lane-run/worker.md`にある。
検収の手順は`agent-toolkit:process-wi/references/lane-run/reviewer.md`にある。

## 主な手順

### 選定とレーン分け

`atk config repos list`の系統ごとに公開検収まで進める。
AWIの選び方、割り当ての順、レーンへの分け方と準備は`agent-toolkit:process-wi/references/selection.md`に従う。

### 統合・公開を行える場所

列（マージキュー）を使うリポジトリでは、統合先へ入れるのは列の担当だけで、レーンは全部`atk lane handoff`で渡す。
ほかのリポジトリでは、マージ用AWIの選定・統合・公開は、公開担当が未設定なら行ってよい。
設定済みの時は、常駐なら自分の場所が公開担当の時、会話から起動したなら担当の常駐の停止を確かめた時に限る（同じ場所でも確かめる。応答なしや照会先なしは停止ではない）。
公開担当は`atk config repos list`、稼働は`atk wi process-loop status`で確かめる。
それ以外は通常レーンを`agent-toolkit:process-wi/references/lane.md`「公開担当へ渡す」に従い渡す。

### 進行の観測

レーン担当は計画から統合（統合できない場所では`atk lane handoff`による引き渡し）まで返事を待たずに進むため、オーケストレーターは`plan_ready`と`integration_ready`に返事をしない。
`atk agents wait`等で`integrated`・`blocked`と終了の返却（`統合完了`・`引き渡し完了`）を受け取り、停滞・`blocked`時は記録から継続・交代・差し戻しを決める。
統合を待たせる理由がある時だけ、先にそのレーンへ伝える。
列を使わないリポジトリの統合の順番は、レーンどうしが`atk lane integrate`で1本ずつ通ることで決まり、統合先が先に進んだレーンは`--restart-review`で取り込み直す。

オーケストレーターは、応答数や会話の大きさで区切る指示を委譲プロンプト（`固有指示`など）へ書かない。
後任へ渡す条件は、担当が規範（`agent-toolkit:delegate/references/subagent.md`「返却と終了」）と容量の通知から判断する。
委譲プロンプトへ写すと通知の前提が抜け、着手前の担当まで交代して、後任が資料とコードを読み直す。

### 監査

GitHubの単回選定前と常駐の監査通知時は、`agent-toolkit:delegate/roles/copilot-review-audit.parent.md`でCopilotの指摘とDependabotのアラートの監査を手配する。

### 公開の時機と単位（オーケストレーターの判断基準）

単回実行は選定分のレーン完了後に公開する。
常駐は統合のたびに`publication`で統合先（dotfilesでは`origin/develop`）へpushし、便を待たない。
定時便はプロジェクトの公開規範で自動起動の対象を確認する。
dotfilesでは`docs/development/design-release.md`「定時便の開始と記録」に従う。
自動起動の対象なら担当を重ねず、記録から未処理の原因を確認する。
それ以外のリリースは締切の伝言ごとに未反映分とCI成功を確かめ、プロジェクトの公開規範で決める。
進行を妨げる不具合の修正が未リリースなら緊急便を判定する。

公開前に`atk run-script check-lane-publication`で未処置WI・未統合差分がないことを確かめる（統合先と同じbranchへ送る時は`--destination`系を付けず`--base`だけを渡す）。
担当を移す時は元の場所で公開を終える。
単回でも全件処置・最終化済みで未統合差分がなく、使い終えたレーンの統合報告と検証結果をレーン外へ引き継ぐ。
`publication`の`回収するレーン`（直接公開は`publish-candidate`の`--lane-record`）に渡して送信後に回収し、残りは理由解消と公開検収の後に`atk lane delete --record <所有登録>`で回収する。

公開担当の手順は`agent-toolkit:publish-changes/SKILL.md`に置き、CIの失敗は同書「CI修正」に従って直してから再投入する。
公開担当とレーン担当が`ユーザー操作依頼:`を返したら、`agent-toolkit:process-loop/SKILL.md`の操作依頼UWIの手順でそのturnに通知する。
公開後にしか確かめられない条件が残るAWIは、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を別のAWIに分けて採用する。

## 注意点

### 処理中の取り込みと追加

- 手動の単回実行では進行中と終了前に`atk wi list --pull`で新着を確かめ、回答・追加指示と、現物で確定した不良を同じ実行へ加える。
  不良は発生未観測や所要増を理由に先送りせず、`agent-toolkit:atk-mode`の先送り条件に当たるものだけ残す。
  ツールのWI（`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」）と、直した不具合の残る経路（`agent-toolkit:exec-review/references/fix.md`「残る経路の指摘への対応」）は、直す費用と比べるそれぞれの基準に従う。
  同期失敗は新着なしとせず、担当中のWIは重複配分せず追送する。
- 単回の移管を決めたオーケストレーターは全体作業契約の`## 完遂事項`へ`- 移管: {"対象":"<登録の対象識別子>","WI":"<ファイル名>","旧担当":"<session_id>","新担当":null}`を置く。
  待つ時は`待機理由`と`再確認時刻`（時差付きISO 8601）を加え、新担当確定時にIDを入れ、担当が引き受けたことを確認してから消す。
- 担当が範囲外として報告した不具合は、メインが`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で扱う。
- ユーザー確認が必要な事項は確認UWIを登録して該当WIに依存を設定し、`atk wi return-to-inbox`で戻して他レーンの進行を止めない。
- `all-repos`実行時も対象別の結果は完了報告へ直接まとめ、読み手のいない中間結果ファイルを作らない。
- セッション終了時は起動した委譲先を`atk agents wait`と`stop`で回収し、通常の`run-skill`セッションは`atk agents-exit-session`で資源を解放する（`process-loop`オーケストレーターはスーパーバイザーの交代管理に任せる）。

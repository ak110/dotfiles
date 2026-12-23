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
選定と配分は`agent-toolkit:process-wi/references/selection.md`、レーン担当の手順は`agent-toolkit:process-wi/references/lane.md`を参照する。
引き渡しの受領と、まれなWIの終了区分は`agent-toolkit:process-wi/references/integration.md`を参照する。
Copilot監査は`agent-toolkit:process-wi/references/review-audit.md`を参照する。
`lane-run`の下調べ・実装は`agent-toolkit:process-wi/references/lane-run/reader.md`と`agent-toolkit:process-wi/references/lane-run/worker.md`に置く。
`lane-run`の検収は`agent-toolkit:process-wi/references/lane-run/reviewer.md`に置く。

## 主な手順

### オーケストレーターの手順

#### 選定

`atk config repos list`の系統ごとに公開検収まで進める。
`agent-toolkit:process-wi/references/selection.md`「選定」のコマンドで、依存・前提を満たし保留・回答待ちでないAWIを選ぶ。

#### レーン分けと配分

マージ用AWIの選定・統合・公開は、公開担当が未設定なら行ってよい。
設定済みの時は、常駐なら自分の場所が公開担当の時、会話から起動したなら担当の常駐の停止を確かめた時に限る（同じ場所でも確かめる。応答なしや照会先なしは停止ではない）。
公開担当は`atk config repos list`、稼働は`atk wi process-loop status`で確かめる。
それ以外は通常レーンを`agent-toolkit:process-wi/references/lane.md`「公開担当へ渡す」に従い渡す。
`atk wi list --selection-candidates`の出力順（優先度、古い順）に上から割り当てる。
割り当てから外せる場合は`agent-toolkit:process-loop/references/judgments.md`「選定」の3つに限る。
自由記入のある回答済みUWIは、割り当ての前に`agent-toolkit:manage-wi/references/records.md`「回答済みUWIの取り込み」で調べて返事をするかを決める。
通常のAWIは8〜12件ずつ、書込先が重なるものを優先して束ねる（`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」）。
複数件か複雑な変更だけ処理対象WI一覧を作る。

#### 進行の観測

レーン担当は計画から統合（統合できない場所では`atk lane handoff`による引き渡し）まで返事を待たずに進むため、オーケストレーターは`plan_ready`と`integration_ready`に返事をしない。
`atk agents wait`等で`integrated`・`blocked`と終了の返却（`統合完了`・`引き渡し完了`）を受け取り、停滞・`blocked`時は記録から継続・交代・差し戻しを決める。
統合を待たせる理由がある時だけ、先にそのレーンへ伝える。
統合の順番は、レーンどうしが`atk lane integrate`で1本ずつ通ることで決まり、統合先が先に進んだレーンは`--restart-review`で取り込み直す。

オーケストレーターは、応答数や会話の大きさで区切る指示を委譲プロンプト（`固有指示`など）へ書かない。
後任へ渡す条件は、担当が規範（`agent-toolkit:delegate/references/subagent.md`「返却と終了」）と容量の通知から判断する。
委譲プロンプトへ写すと通知の前提が抜け、着手前の担当まで交代して、後任が資料とコードを読み直す。

#### 監査担当のDependabot判定

GitHubの単回選定前と常駐の監査通知時は`agent-toolkit:process-wi/references/review-audit.md`で監査を手配する。
監査担当は`pending`の`default_branch`の`revision`で次を判定する。

- `edit`が`allow`のリポジトリで、マニフェスト不在（404）か、ロックファイルの解決版が当該エコシステムの規則で修正済みと確かめたアラートだけを却下する。
  却下理由は280文字以内でマニフェスト・パッケージ・確認SHA・両版または不在を示し、`agent-toolkit:review-external-writes`で点検する。
  API成功・番号一致・`state=dismissed`で確定し、誤却下は`open`に戻す。
- ベースだけ修正済みなら反映待ち、脆弱な版が残るか修正版不明・比較不能なら要修正として開いたまま報告する。
- 却下確定・反映待ち・要修正だけ`atk review-audit mark --repo <owner/repo> --revision <確認SHA> dependabot:<番号>`で記録する。
  却下失敗と未判定は再取得へ残す。

#### 公開の時機と単位（オーケストレーターの判断基準）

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

### レーン担当の工程

着手から統合・引き渡し・報告までの手順は`agent-toolkit:process-wi/references/lane.md`に置く。
単回の`process-wi`で複数のレーンを動かす時も同じ手順とする。

### 公開担当の手順

`agent-toolkit:publish-changes/SKILL.md`とプロジェクト固有の公開手順に従い、push前の最終検証、push、CI待機、リリースや稼働反映確認までを一貫して完了させる。
使い方が変わる場合は操作を減らす方法を先に検討し、既存の利用ガイドを同じ公開で更新して配備前の準備を済ませる。
使い方が変わった公開後は認可済みの環境で反映と稼働版を確かめ、変更後の使い方・元AWI・環境別の結果と残る操作・ガイドの所在（あれば）を通知UWI（`--question-type=report`）で届ける。

公開・反映の再開にユーザー自身の操作が要る時は、公開担当は`external_wait`の「続行できない理由」に`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を記す。
レーン担当も`blocked`の報告に同じ欄を書く（`agent-toolkit:process-wi/references/lane.md`「レーンの相の報告」）。
受け取ったオーケストレーターは`agent-toolkit:process-loop/SKILL.md`の操作依頼UWIの手順でそのturnに通知する。

#### CI修正

公開先のCIが失敗したら、対象リポジトリの復旧手順を確かめる。
他の作業への影響と復旧時間を比べ、安全に切り離せる原因の変更を取り消す場合も修正と同様に検証し、直してから再投入する。
失敗の切り分けと直し方は`agent-toolkit:publish-changes/SKILL.md`「CI失敗の証拠と対処」に従い、直した分の検証と独立コンテキストレビューを経て再度CIを通す。
CI修正担当が`pyfltr run`を直接起動する時は`--slot-priority`を付ける（pyfltrは優先の環境変数を読まないため）。

#### 反映後の観測と効果記録

再開時は最新の記録が観測だけなら再実装せず観測から始める。
今できる確認を終え、公開後の必須確認だけが残るAWIは`延期adopt`とする。
統合前に次のコマンドで再開記録を保存する。
判定は保存した値（frontmatterの`observation`）だけを読み、本文の`## 反映後の観測の再開記録`は値から作った表示なので、本文を直しても再開の判定は変わらない。

```sh
atk wi record-observation <AWI> --commit <承認HEADに含まれる完全OID> --remaining-file <未達条件・担当・観測先・契機・手段を書いたファイル> --earliest <時差付きISO 8601かunknown> --deadline <時差付きISO 8601の確認期限> --plan <拡張子付きファイル名か計画なし>
```

更新する時は、変わった値だけを同じコマンドで渡す。
反映を確かめたら`--reflected-head <実装を含む公開済み完全OID> --reflected-at <時差付きISO 8601> --reflected-result <原本の所在と観測版>`を、待ちがなければ`--no-wait`も渡す。
公開検収までは`processing`を保ち、自然発生待ちは最終化後に`pick-wi-check`（選定原本なしなら`atk lane delete --lane <割当識別子>`）の`--handoff-observation <WI>`で引き渡す。
観測だけを残して担当が終了し、`inbox`へ戻ったAWIは、観測できる最も早い時刻まで選定しない。
時刻が不明なら反映の記録か確認期限を待つ。
達成時は実装commitを関連付けて採用する。
未観測なら到達できる環境と起動元を調べ、自力で整えられる前提は自分で整える。
動作確認が自分でできない時の扱いは`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」に従う。
実行レビューの判定と、ユーザーの画面・設定・クリップボードに触れずに行える確認の結果で採否を決め、確かめられない項目を未確認として`## 処理結果`に書く。
既知の不良と、明示された要件の未達は、未確認に含めない。
将来の観測時刻が分かれば既存の遅い期限を保って冷却期限を設定し、不明で後から自力で確認できるなら`processing`で期限までに再確認する。
観測で未達が判明したら、観測commit・未達条件・操作・実結果・証拠の所在をファイルに書き、`atk wi record-observation <AWI> --resume reimplement --remaining-file <ファイル>`で保存する。
`atk wi return-to-inbox`で戻すのは公開検収・記録保存・統合済みのマージ指定解除・待ち期限の設定や解除を確認してからとする。
反映後の稼働観測や事後検証が完成条件に含まれるAWIは、観測結果を確認してWIまたは効果記録へ追記し、即時解消できない異常があればロールバックまたは後続AWI起票で対処する。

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

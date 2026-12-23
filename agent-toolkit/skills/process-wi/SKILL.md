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
割り当ての順は`agent-toolkit:process-loop/references/judgments.md`「選定」に従う。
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

#### 公開後の確認

公開後にしか確かめられない完成条件が残るAWIも、実装を統合する時に採用し、残る条件だけを期日付きの別のAWIで確かめる。
今できる確認を全部終えてから、統合か`atk lane handoff`の前に次を実行し、元のAWIは通常どおり採用する。

```sh
atk wi check-after-release <AWI> --body-file <未確認の条件を元の文のまま、見る場所・操作・合格と不合格の基準と一緒に書いたファイル> --at <確かめ始める期日。時差付きISO 8601>
```

元のAWIの`## 処理結果`には、未確認の条件が残ることと、分けたAWIの名前が入る。
採用のメモと報告には、確かめた条件だけを確かめたと書く。
分けるのは、公開後の確認と、公開後にしか行えない短い操作（ほかのプロジェクトへの追従のAWIの登録など）だけとし、実装が残るAWIは採用しない。
既知の不良は未確認の条件にせず、分ける前に直す。
自然に起きる事象だけを待つ条件も分けず、隔離した再現、試験、既存の記録などの代わりの確認で判定し、確かめられなかった部分を未確認としてメモと報告に書く。

分けたAWI（候補の一覧の「公開後の確認」）は、期日が来たらレーンに割り当てない。
期日の来た分をまとめて1つの担当に渡し、担当は`atk wi start-processing`で着手して、本文の手順を計画なしで実行する。

- 先に、確かめる環境の版が元のAWIの実装commitを含むと確かめる。
  到達できる環境と起動元を調べ、自分で整えられる前提は自分で整える。
  動作確認が自分でできない時は`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」に従う。
- 合格: 操作、実際の結果、証拠の所在をメモに書いて採用する。
- 不合格: `atk wi edit`で本文を、結果と直す内容・完成条件に書き換え、frontmatterに`observes: ""`と書いて通常のAWIに変える。
  `inbox`へ戻してレーンで直し、害が続くなら先に変更を取り消す。
- 元のAWIがまだ公開されていない: 公開されるまで、`atk wi return-to-inbox <AWI> --recheck`で待つ。
- 公開されたが、まだ確かめられない: `atk wi return-to-inbox <AWI> --cooldown-until <次の期日> --cooldown-reason <理由>`で延ばす。
  次の期日が分からなければ、`--cooldown-until`と`--cooldown-reason`の代わりに`--recheck`を付ける。
  公開された後に2回延ばしても確かめられなければ、上の代わりの確認で判定し、確かめられなかった部分を未確認としてメモと報告に書いて採用する。
- 元のAWIが不採用で終わっていれば、分けたAWIも不採用で閉じる。

2026年12月23日までの形で、frontmatterの`observation`が`resume: observe`のまま終わっていないAWIは、所有する担当が本文を追記まで読み、次のどちらかにする。

- 確認だけが残る: `残る条件`を`--body-file`に写して分け、元のAWIを採用する。
- 実装が残るか、確かめて未達だった: 残る作業（未達なら操作と実際の結果も）をファイルに書き、`atk wi record-observation <AWI> --resume reimplement --remaining-file <ファイル>`を実行してから、通常のAWIとして続ける。
  実行しないと、`inbox`では期日まで選定されず、統合では確認だけが残るAWIとして扱われる。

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

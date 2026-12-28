---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザーか`atk run-skill`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律モードで進める。
---

# AWIの自律処理

## 目的

対象リポジトリ（`single-lane`は1レーン直列、`all-repos`は登録済み全リポジトリ横断）のAWIを選定工程・レーン工程・公開工程の3工程にわたり実装・`実行レビュー`・取り込み・公開まで滞りなく進め、検証済みの変更を公開先へ届ける。
レーン担当の手順は`agent-toolkit:process-wi/references/lane.md`にある。
ブランチで渡されたレーン（`取り込み待ち`）の受領、マージ用AWIの取り込み、まれなWIの終了区分は`agent-toolkit:process-wi/references/integration.md`にある。

## 主な手順

### 選定とレーン分け

`atk config repos list`のブランチごとに`公開後の確認`まで進める。
AWIの選び方、割り当ての順、レーンへの分け方と準備は`agent-toolkit:process-wi/references/selection.md`に従う。

### 取り込み・公開を行える場所

マージキューを使うリポジトリでは、統合先へ取り込むのはマージキュー担当だけで、レーンはブランチで渡す。
ほかのリポジトリでは、マージ用AWIの選定・取り込み・公開は、公開担当の場所が未設定なら行ってよい。
設定済みの時は、常駐なら自分が公開担当の場所の時、会話から起動したなら担当の常駐の停止を確かめた時に限る（同じ場所でも確かめる。応答なしや照会先なしは停止ではない）。
公開担当の場所は`atk config repos list`、稼働は`atk wi process-loop status`で確かめる。
どちらで渡すかは`atk lane submit`が設定から決めるため、レーン担当へ指示しない。

### 進行の観測

レーン担当は着手から`atk lane submit`まで返事を待たずに進み、途中の報告をしない。
`atk agents wait`等で終了の返却（`取り込み完了`・`取り込み待ち`・`続行できない区分`）を受け取り、停滞と`続行できない区分`の時は記録から継続・交代・差し戻しを決める。
取り込みを待たせる理由がある時だけ、先にそのレーンへ伝える。
マージキューを使わないリポジトリでは、レーンどうしが`atk lane submit`で1本ずつ順に取り込む。

オーケストレーターは、応答数や会話の大きさで区切る指示を委譲プロンプト（`固有指示`など）へ書かない。
後任へ渡す条件は、担当が規範（`agent-toolkit:delegate/references/subagent.md`「返却と終了」）と容量の通知から判断する。
委譲プロンプトへ写すと通知の前提が抜け、着手前の担当まで交代して、後任が資料とコードを読み直す。

### 監査

GitHubの単回実行の選定前と常駐の監査通知時は、`agent-toolkit:delegate/roles/copilot-review-audit.parent.md`でCopilotの指摘とDependabotのアラートの監査を手配する。

### 公開の時機と単位（オーケストレーターの判断基準）

レーンの`取り込み完了`を受けるたびに、公開を待たずに`agent-toolkit:publish-changes/SKILL.md`「ローカルの開発環境への反映」を始める（省く条件も同じ節にある）。
単回実行は選定分のレーン完了後に公開する。
常駐は取り込みのたびに`publication`で統合先へプッシュする。
公開担当の場所の常駐は、`pyproject.toml`に`[tool.agent-toolkit.scheduled-release]`がある最初の担当リポジトリの定時便を自動で始める。
その便には担当を重ねず、`atk wi process-loop status --local`の「記録:」のディレクトリにある`scheduled-releases.json`で未処理の原因を確認する。
それ以外のリリースは締切の伝言ごとに（巡回先に上の設定がなく伝言が来ない場所では公開時に）未反映分とCI成功を確かめ、プロジェクトの公開規範で決めて、リポジトリごとの結果か見送りの理由を記録へ残す。
進行を妨げる不具合の修正が未リリースなら緊急便を判定する。

担当を移す時は元の場所で公開を終える。
単回実行でも公開前に全件が処置済みで未取り込みの差分がないことを確かめ、使い終えたレーンの検証結果をレーンの外へ残す。
使い終えたレーンは`publication`の`回収するレーン`に渡し（直接公開では自分で）、`agent-toolkit:publish-changes/SKILL.md`「公開後の片付け」のとおり回収する。

公開担当の手順は`agent-toolkit:publish-changes/SKILL.md`に置き、CIの失敗は同書「CI修正」に従って直してから再投入する。
公開担当とレーン担当が`ユーザー操作依頼:`を返したら、`agent-toolkit:process-loop/SKILL.md`の操作依頼UWIの手順でそのターンに通知する。
公開後にしか確かめられない条件が残るAWIは、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を別のAWIに分けて採用する。

## 注意点

### 処理中の取り込みと追加

- 単回実行では進行中と終了前に`atk wi list --pull`で新着を確かめ、回答・追加指示と、現物で確定した不良を同じ実行へ加える。
  不良は発生未観測や所要増を理由に先送りせず、`agent-toolkit:atk-mode`の先送り条件に当たるものだけ残す。
  ツールのWI（`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」）と、直した不具合の残る箇所（`agent-toolkit:exec-review/references/fix.md`「残る箇所の指摘への対応」）は、直す費用と比べるそれぞれの基準に従う。
  同期失敗は新着なしとせず、担当中のWIは重複配分せず追送する。
- 単回実行でWIを別の担当へ移す時は、旧担当の終了と、新担当が引き受けたことを確かめるまで移管を終えたと扱わない。
- 担当が範囲外として報告した不具合は、メインが`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」で扱う。
- ユーザー確認が必要な事項は質問UWIを登録して該当WIに依存を設定し、`atk wi return-to-inbox`で戻して他レーンの進行を止めない。
- `all-repos`実行時も対象別の結果は完了報告へ直接まとめ、読み手のいない中間結果ファイルを作らない。
- セッション終了時は起動した委譲先を`atk agents wait`と`atk agents stop`で回収する。
  公開を通らなかった時も、`agent-toolkit:publish-changes/SKILL.md`「公開後の片付け」の手順1と2で使い終えたレーンと登録外の資源を片付ける。
  通常の`run-skill`セッションは`atk agents-exit-session`で終える（`process-loop`オーケストレーターはスーパーバイザーの交代管理に任せる）。

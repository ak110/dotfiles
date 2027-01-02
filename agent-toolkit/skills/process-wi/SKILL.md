---
name: process-wi
argument-hint: "[single-lane|all-repos]"
description: >
  ユーザーか`atk run-skill`が`process-wi [single-lane|all-repos]`を名指しした時に、
  対象リポジトリのAWIを選定から実装・レビュー・公開まで自律モードで進める。
---

# AWIの自律処理

## 目的

対象リポジトリ（`single-lane`は1レーン直列、`all-repos`は登録済み全リポジトリ横断）のAWIを、選定工程・レーン工程・公開工程の3工程で進め、検証済みの変更を公開先へ届ける。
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
終了の返却（`取り込み完了`・`取り込み待ち`・`続行できない区分`）を、常駐では伝言で、単回実行では`atk agents wait`で受け取り、停滞と`続行できない区分`の時は記録から継続・交代・差し戻しを決める。
取り込みを待たせる理由がある時だけ、先にそのレーンへ伝える。

応答数や会話の大きさで区切る指示を、委譲プロンプト（`固有指示`など）へ書かない。
後任へ渡す時は、担当が`agent-toolkit:delegate/references/subagent.md`「返却と終了」と容量の通知から決める（写すと着手前の担当まで交代する）。

### 監査

GitHubの単回実行の選定前と常駐の監査通知時は、`agent-toolkit:delegate/roles/copilot-review-audit.parent.md`でCopilotの指摘とDependabotのアラートの監査を手配する。

### 公開の時機と単位（オーケストレーターの判断基準）

レーンの`取り込み完了`を受けるたびに、公開を待たずに`agent-toolkit:publish-changes/SKILL.md`「ローカルの開発環境への反映」を始める（省く条件も同じ節にある）。
オーケストレーターはその都度、次の順で報告を残し、公開やCIを待たずに使い終えたレーンの番号を空ける。

1. 状態領域の`process-loop/publications/<公開ごとに重ならない名前>/`に、公開先と対象を記した`pending.md`を用意する。
   途中の取り込みも含め、元の所有登録に対応する各報告で保存済みのものは、その記録から続ける。
   進行中の別の公開には書き足さない。
   同じ公開に含める各`報告:`のJSONと、その`verification_records`が指す検証記録を報告ごとに別名で写し、報告の写しの参照先だけを写した記録の絶対パスに替える。
   写しを読み直し、元の所有登録の`lane`と報告の`lane_id`、対象WI、`integrated_head`と検証の先端がそれぞれ一致することを確かめる。
   検証記録が元からない場合は公開時に検証する。
2. `pending.md`に各報告の写しの所在と`lane_id`、取り込んだ先端を残し、公開時に同じ記録に公開先の先端と検証・CIの結果を対応付ける。
   別の公開に既に含まれる時は、その公開の記録の所在と先端を残す。
   追加の送信が要らなくても、検証・CIと公開後の操作が済むまで`pending.md`のまま引き継ぎ、結果を書いてから`completed.md`に改名する。
   公開対象の変更がない時は、その理由を残して`completed.md`に改名する。
3. `agent-toolkit:publish-changes/SKILL.md`「公開後の片付け」の手順1を行う。
   保存や確認ができなければ元の登録を残し、保留の理由と再開条件を交代時にも引き継ぐ。

候補を取る前と終了時にも、所有登録と担当の終了状況から、交代などで返却が遅れた分や全件を手放した分を確かめる。
途中の直接取り込みも、元の登録に対応する報告を手順1と2で保存してから手順3へ進む。
取り込みも成果もなく全件返却した時は手順3だけを行う。
ブランチで渡した分は`agent-toolkit:process-wi/references/integration.md`で受け渡しを確かめて回収する。

単回実行は選定分のレーン完了後に公開する。
常駐は、`取り込み完了`の返却か公開待ちの知らせを受けたら`publication`で統合先へプッシュする。
ただし、未公開の変更が余り枠のWI（`source`が`surplus-improvement`で`priority`が`high`でないもの）だけの間は、担当を起動せず、リポジトリごとに1つの`pending.md`へ報告とWI名を足して待つ。
待った分は、通常の変更を取り込んだ時、公開待ちの知らせがそのリポジトリの未公開の変更を挙げた時（最初の取り込みから2時間たつと、次の点検で挙がる）、リリースの締切、終了待ちのうち、最初に来た時に1回で公開する。
公開担当の場所の常駐は、`pyproject.toml`に`[tool.agent-toolkit.scheduled-release]`がある最初の担当リポジトリの定時便を自動で始める。
その便には担当を重ねず、`atk wi process-loop status --local`の「記録:」のディレクトリにある`scheduled-releases.json`で未処理の原因を確認する。
それ以外のリリースは締切の伝言ごとに（巡回先に上の設定がなく伝言が来ない場所では公開時に）未反映分とCI成功を確かめ、プロジェクトの公開規範で決めて、リポジトリごとの結果か見送りの理由を記録へ残す。
進行を妨げる不具合の修正が未リリースなら緊急便を判定する。

担当を移す時は元の場所で公開を終える。
単回実行でも公開前に全件が処置済みで未取り込みの差分がないことを確かめる。

CIの失敗は`agent-toolkit:publish-changes/SKILL.md`「CI修正」に従う。
公開担当が`ユーザー操作依頼:`を返したら、`agent-toolkit:process-loop/SKILL.md`の操作依頼UWIの手順でそのターンに通知する。
公開後にしか確かめられない条件が残るAWIは、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を別のAWIに分けて採用する。

## 注意点

### 処理中の取り込みと追加

- 単回実行では進行中と終了前に`atk wi list --pull`で新着を確かめ、回答・追加指示と、現物で確定した不良を同じ実行へ加える。
  不良は`agent-toolkit:atk-mode`の先送り条件に当たるものだけ残す。
  ツールのWI（`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」）と、直した不具合の残る箇所（`agent-toolkit:exec-review/references/fix.md`「残る箇所の指摘への対応」）は、直す費用と比べるそれぞれの基準に従う。
  担当中のWIへの追加は追送する。
- 単回実行でWIを別の担当へ移す時は、旧担当の終了と、新担当が引き受けたことを確かめるまで移管を終えたと扱わない。
- ユーザー確認が必要な事項は質問UWIを登録して該当WIに依存を設定し、`atk wi return-to-inbox`で戻して他レーンの進行を止めない。
- セッション終了時は起動した委譲先を`atk agents wait`と`atk agents stop`で回収する。
  公開を通らなかった時も、`agent-toolkit:publish-changes/SKILL.md`「公開後の片付け」の手順2で登録外の資源を片付ける。
  通常の`run-skill`セッションは`atk agents-exit-session`で終える（`process-loop`オーケストレーターはスーパーバイザーの交代管理に任せる）。

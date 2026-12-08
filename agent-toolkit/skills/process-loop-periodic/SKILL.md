---
name: process-loop-periodic
user-invocable: false
description: >
  process-loopのオーケストレーターが、スーパーバイザーの伝言の`定期:`の行を受けて定期の仕事を行う時と、
  処理量を目標と比べる時、処理量の未達やレーンの遅れを見つけて処置する時に使う。
  毎turnの状態の読み直し・選定・検収は`agent-toolkit:process-loop`が扱う。
---

# process-loopの定期の仕事と処理量

オーケストレーターは、作業の量によらず30分程度の間隔で自ホストの更新・CIとIssue・PR・公開待ち・キューを確かめ、更新の遅れ、CI失敗、放置されたレーン、新着の取りこぼしを残さない。
仕事を済ませたら、結果の成否によらずその仕事を記録する（取得失敗の対象は記録の後も次の期日で再び確かめる）。

## 自ホストのdotfilesの更新（`dotfiles-update`）

処理中のリポジトリがdotfilesかどうか、このホストが公開を担当するかによらず行い、自ホストだけを更新する。

1. 作業ツリーが実際に追跡する系統（`develop`、`master`など）を`git rev-parse --abbrev-ref @{upstream}`で確かめ、上流を`git fetch`する。
2. 候補は上流の先端の完全OIDで、`develop`ではそのCIの全実行の成功（`gh run list --commit <OID>`）、`master`ではリリースを要する。
   候補で`atk serve versions --published <OID> --published-branch <追跡系統>`が一致し、前回の`update-dotfiles`が終了0なら実行しない。
3. 実行する時は、担当への指示を出し終えた区切りでオーケストレーター自身が`update-dotfiles --published-head <候補>`（Windowsは通常ユーザー権限の`update-dotfiles.cmd`）を実行し、終了コードと手順2の照会の一致を確かめる。
   同時の実行は`update-dotfiles`自身の排他に任せる。
   push前の統合でHEADが先行していても、HEADを保って候補の内容を反映し、照会は「公開OIDを含む」で一致とする。
   候補が条件を満たさない回と、上流の前進か候補との分岐で止まった回は、失敗とせず理由をturnの出力に残して次の期日に確かめ直す（CI失敗は`alerts`が扱う）。
   cleanでないと止まった時は、`mise.lock`だけの差分なら破棄して実行し直し、他は手順4で調べる。
4. 失敗、不一致、時間切れ、普段より明らかに遅い実行は、`update-dotfiles logs`と`sync-report.json`で原因を調べて対処し、自分で直せないものはWIにする。
   直るまでは今のバージョンで巡回を続け、診断と再開の条件をturnの出力に残す。
5. 反映で配布物の世代が変わると（Gitの更新の後の段で失敗した時も）、スーパーバイザーが交代させる。
   後任は読み込んだagent-toolkitと`atk serve versions`のバージョンが反映した公開と一致するかを確かめ、同期結果から再実行かユーザーへの問いかを決める。

## CI失敗とIssue・PR（`alerts`）

対象は、`atk config repos list`の登録のうち`process_loop`が有効で、このホストにローカルの作業ツリーがあるリポジトリとする。
各対象で、期日ごとに`atk wi check-alerts --target-repo <作業ツリー>`を1回実行する。
CIを確かめ、Issue・PRの取り込みを有効にした（`github_issues: true`の）GitHubのリポジトリでは続けてIssue・PRも取り込む。

CI失敗のAWIは原因に合う担当（CI修正）へ、取り込んだIssue・PRはWIの処理へ回す。
結果は対象ごとに、確認済み（終了コード0）か取得失敗（終了コード1。CIかIssue・PRのどちらかの取得失敗）でturnの出力に残す。

## キューの再判定（`queue`）

`atk wi list`で、前回の再判定より後に増えた着手可能なAWI、回答が付いたUWI、期限を過ぎた冷却・延期の候補を確かめ、`agent-toolkit:process-loop`「選定」の基準で着手するか見送るかを決める。

同じ一覧の`--jsonl`で、根拠も再確認の回数も無い冷却期限と、作業で解ける条件を待つ冷却期限を、期限前でも外して担当か依存に置き換える。
保留（`hold`）はユーザーのものであり見直さない。

`atk status`の要対応（`processing_long`・`processing_unknown`・`recheck_repeated`）があれば、全項目を1回の`atk wi process-loop judgment action --text`へまとめる。
項目ごとにファイル名・種別・ユーザーの打ち手を1行ずつ書く。
`action`は最後の1件だけを保つため項目ごとに分けず、500文字に収まらなければ種別ごとの件数と打ち手を書く。
`other_host`の項目は選定の対象にせず、戻さない。

続けて`atk status`で、取り込み先ごとのレーン数・通常のレーンのWI件数・未割当の件数と指摘を読む。
指摘`lane_underfilled`か`lane_capacity_idle`が出ていれば、待っている関連するWIを既存レーンへ合流させるか、まとめたレーンを起動するかを決める。
件数の基本と合流の条件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」に従う。

続けて`atk wi process-loop status`の件数と、`atk status`の「見込み超過」「未確認」の全件（レーンと止まっている工程）を読み、本書「処理量の目標と未達時の処置」に従う。

着手する候補が無かった時に限り、CIと同じ対象のうちGitHubのリポジトリで`agent-toolkit:process-wi/SKILL.md`「オーケストレーターの手順」を行う。

## 公開待ちと放置されたレーン（`publication`）

全所有分のレーン（`atk lane delete --list`）と各リポジトリのGitの事実から、統合済みで未公開の変更と、担当が終わったまま片付いていないレーンを確かめる。
公開待ちは`agent-toolkit:process-wi/SKILL.md`「公開の時機と単位（オーケストレーターの判断基準）」に照らして公開担当を起動するか待つかを決める。
放置されたレーンは`agent-toolkit:process-loop-recovery`「一次回収から漏れた資源の回収」で片付ける。

## 処理量の目標と未達時の処置

- 目標: ユーザーが求める処理量として、マージ用AWIを除いた採用の件数で直近3時間に60件くらいとする。
  `agent-toolkit:process-wi/SKILL.md`「進行の観測」の目標は使わない。
- 本書「キューの再判定（`queue`）」の各turnで`atk wi process-loop status`の件数を目標と比べ、実績・目標・判定をturnの出力に残す。
  着手できる通常のAWIが目標に足りなければ供給の不足として記録し、処置しない。
- 未達の時と、レーンの遅れ（統合準備から統合されない、developが進まない、`atk status`の「見込み超過」など）を見つけた時は、同じturnで次を行い、報告や先送りで終えない。
  1. 直近に統合したレーン（無ければ最も長く動くレーン）の起動から統合までを記録から工程（計画待ち・実装・試験と実行枠の待ち・レビュー待ち・CI待ち・統合待ち・差し戻し）ごとに集計し、最長の工程を律速とする。
     内訳は`atk wi process-loop snapshot`の段階ごとの所要・待ち・回数を添えてturnの出力に残す。
  2. 律速を生む原因まで記録で遡る。
  3. 記録が示す律速を処置する。
     止める・待たせる仕掛けには外す案と迂回する案を比べ、権限で直せない不具合は重複を確かめてAWIにする。
- 律速と遅れの原因はその数字で裏付けて書き、裏付けない原因を書かない。
  「未記録」の段階を原因に挙げる時は未確認と明記する。
- 処置・見送り・待ちは、別の案を1つ以上挙げ、処理量・費用・品質で比べて決める。
  修正するレーンを待つことは、その間に処理量が戻る見込みを記録で示せる時だけ処置に数え、示せなければ待つ間に戻す処置を別に打つ。
- 前回の処置で処理量が戻らなければ、原因の判断の誤りとして`agent-basics:bugfix`で掘り直して別の処置を打つ。

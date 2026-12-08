# 定期の仕事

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

`atk wi list`で、前回の再判定より後に増えた着手可能なAWI、回答が付いたUWI、期限を過ぎた冷却・延期の候補を確かめ、本スキル「選定」の基準で着手するか見送るかを決める。

同じ一覧の`--jsonl`で冷却期限も見直す。
根拠（`cooldown_reason`）も再確認の回数（`cooldown_recheck`）も無い冷却期限と、作業で解ける条件を待つ冷却期限は、期限前でも外して担当か依存に置き換える。
保留（`hold`）はユーザーが置いたものであり、見直しの対象にしない。

`atk status`の要対応には、着手から長い処理中（`processing_long`）、所有者の生死を判定できない処理中（`processing_unknown`）、再確認の待ち直しが続く項目（`recheck_repeated`）が出る。
これらがあれば、項目ごとに`atk wi process-loop judgment action --text '<打ち手>'`でユーザーの打ち手（戻すか続けるか、待ち続けるか取り下げるか）として記録する。
所有は時刻で戻さないため、これらはユーザーが画面から判断する。
所有者のホストが判定する（`other_host`）項目は拾わず、戻さない。

続けて`atk wi process-loop exec -- status`で、取り込み先ごとのレーン数・通常のレーンのWI件数・未割当の件数と指摘を読む。
指摘`lane_underfilled`か`lane_capacity_idle`が出ていれば、待っている関連するWIを既存レーンへ合流させるか、まとめたレーンを起動するかを決める。
件数の基本と合流の条件は`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」に従う。

続けて`atk wi process-loop status`の件数と、`atk status`の「見込み超過」「未確認」の全件（レーンと止まっている工程）を読み、`agent-toolkit:process-loop/SKILL.md`「処理量の目標と未達時の処置」に従う。

着手する候補が無かった時に限り、CIと同じ対象のうちGitHubのリポジトリで`agent-toolkit:process-wi/SKILL.md`「オーケストレーターの手順」を行う。

## 公開待ちと放置されたレーン（`publication`）

全所有分のレーン（`atk wi process-loop exec -- lane delete --list`）と各リポジトリのGitの事実から、統合済みで未公開の変更と、担当が終わったまま片付いていないレーンを確かめる。
公開待ちは`agent-toolkit:process-wi/SKILL.md`「公開の時機と単位（オーケストレーターの判断基準）」に照らして公開担当を起動するか待つかを決める。
放置されたレーンは`agent-toolkit:process-loop/references/resource-recovery.md`で片付ける。

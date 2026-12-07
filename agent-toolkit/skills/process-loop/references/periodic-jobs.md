# 定期の仕事

オーケストレーターは、作業の量によらず30分程度の間隔で自ホストの更新・CIとIssue・PR・公開待ち・キューを確かめ、更新の遅れ、CI失敗、放置されたレーン、新着の取りこぼしを残さない。
スーパーバイザーは仕事ごとの期日を、オーケストレーターが`atk wi process-loop periodic-done <仕事>`で記録した前回の実施から数え、期日を過ぎた仕事を`定期:`の行で渡す。
仕事を済ませたら、結果の成否によらずその仕事を記録する（取得失敗や未確認の対象は記録の後も次の期日で再び確かめる）。

## 自ホストのdotfilesの更新（`dotfiles-update`）

処理中のリポジトリがdotfilesかどうか、このホストが公開を担当するかによらず行い、自ホストだけを更新する（他ホストへの反映は公開担当が行う）。

1. 自ホストのdotfilesの作業ツリーが実際に追跡している系統（私用のホストは`develop`、それ以外は`master`など）を`git rev-parse --abbrev-ref @{upstream}`で確かめ、その上流を`git fetch`する。
2. 上流に作業ツリーのHEADより新しい公開済みの更新（`develop`ではCIが成功したコミット、`master`ではリリース）が無く、前回の`update-dotfiles`が終了0だった時は実行しない。
3. 実行する時は、担当への指示を出し終えた区切りでオーケストレーター自身が`update-dotfiles`（Windowsは通常ユーザー権限の`update-dotfiles.cmd`）を実行し、終了コードを確かめる。
   同時の実行は`update-dotfiles`自身の排他に任せる。
   続けて`atk serve versions --published <上流の完全OID> --published-branch <追跡系統>`で稼働版が上流のOIDと一致することを確かめる。
4. 失敗、不一致、時間切れ、普段より明らかに遅い実行は、`update-dotfiles logs`と`sync-report.json`で原因を調べて対処し、自分で直せないものはWIにする。
   直るまでは今のバージョンで巡回を続け、診断と再開の条件をturnの出力に残す。
5. 反映で配布物の世代が変わると（Gitの更新の後の段で失敗した時も）、スーパーバイザーが交代させる。
   後任は交代後の確認として、読み込んだagent-toolkitと`atk serve versions`のバージョンが反映した公開と一致するかを確かめ、同期結果を読んで再実行かユーザーへの問いかを決める。

## CI失敗とIssue・PR（`alerts`）

対象は、`atk config repos list`の登録のうち`process_loop`が有効で、このホストにローカルの作業ツリーがあるリポジトリとする。
各対象で、期日ごとに次のどちらか1回だけを実行する。

- Issue・PRの取り込みを有効にした（`github_issues: true`の）GitHubのリポジトリ: `atk wi check-alerts --periodic --target-repo <作業ツリー>`。
  CIの確認とIssue・PRの取り込みを1回で行う。
  「定期確認を省略しました」はCLI側の30分の間隔判定かロックの競合で照会を省いた結果で、直前の照会の成功を意味しない。
  未確認として扱い、同じ期日の中では取り直さない。
- それ以外: `atk wi check-alerts --target-repo <作業ツリー>`（`--periodic`なし）でCIだけを確かめる。
  取り込みが無効なGitHubのリポジトリへ`--periodic`を付けるとCIの確認まで省かれるので付けない。

CI失敗のAWIは原因に合う担当（CI修正）へ、取り込んだIssue・PRはWIの処理へ回す。
結果は対象ごとに、確認済み（照会が成功した）・取得失敗・未確認（省略された）のどれかでturnの出力に残す。

## キューの再判定（`queue`）

`atk wi list`で、前回の再判定より後に増えた着手可能なAWI、回答が付いたUWI、期限を過ぎた冷却・延期の候補を確かめ、本スキル「選定」の基準で着手するか見送るかを決める。
急ぎ（`priority: urgent`）の新着はスーパーバイザーが期日を待たずに`urgent-`の行で渡すので、この期日では拾い残しだけを確かめる。

続けて`atk wi process-loop exec -- status`で、取り込み先ごとのレーン数・通常のレーンのWI件数・未割当の件数と指摘を読む。
指摘`lane_underfilled`か`lane_capacity_idle`が出ていれば、待っている関連するWIを既存レーンへ合流させるか、まとめたレーンを起動するかを決める。
件数の基本と合流の条件は`agent-toolkit:process-wi/references/orchestration.md`「レーン分けと配分」に従う。

着手する候補が無かった時に限り、CIと同じ対象のうちGitHubのリポジトリで`agent-toolkit:process-wi/references/review-audit.md`「オーケストレーターの手順」を行う。

## 公開待ちと放置されたレーン（`publication`）

全所有分のレーン（`atk wi process-loop exec -- lane delete --list`）と各リポジトリのGitの事実から、統合済みで未公開の変更と、担当が終わったまま片付いていないレーンを確かめる。
公開待ちは`agent-toolkit:process-wi/references/publishing.md`「公開の時機と単位（オーケストレーターの判断基準）」に照らして公開担当を起動するか待つかを決める。
放置されたレーンは`agent-toolkit:process-loop/references/resource-recovery.md`で片付ける。

# 定期の仕事

オーケストレーターは、作業の量によらず30分程度の間隔で自ホストの更新・CIとIssue・PR・公開待ち・キューを確かめ、更新の遅れ、CI失敗、放置されたレーン、新着の取りこぼしを残さない。
仕事を済ませたら、結果の成否によらずその仕事を記録する（取得失敗や未確認の対象は記録の後も次の期日で再び確かめる）。

## 自ホストのdotfilesの更新（`dotfiles-update`）

処理中のリポジトリがdotfilesかどうか、このホストが公開を担当するかによらず行い、自ホストだけを更新する（他ホストへの反映は公開担当が行う）。

1. 作業ツリーが実際に追跡する系統（`develop`、`master`など）を`git rev-parse --abbrev-ref @{upstream}`で確かめ、上流を`git fetch`する。
2. 候補は上流の先端の完全OIDで、`develop`ではそのCIの全実行の成功（`gh run list --commit <OID>`）、`master`ではリリースを要する。
   候補で`atk serve versions --published <OID> --published-branch <追跡系統>`が一致し、前回の`update-dotfiles`が終了0なら実行しない（統合が先に入るHEADで判定しない）。
3. 実行する時は、担当への指示を出し終えた区切りでオーケストレーター自身が`update-dotfiles --published-head <候補>`（Windowsは通常ユーザー権限の`update-dotfiles.cmd`）を実行し、終了コードと手順2の照会の一致を確かめる。
   同時の実行は`update-dotfiles`自身の排他に任せる。
   候補が条件を満たさない回と、候補に無いcommit（push前の統合）か上流の前進で止まった回は、失敗とせず理由をturnの出力に残して次の期日に確かめ直す（CI失敗は`alerts`が扱う）。
   cleanでないと止まった時は、`mise.lock`だけの差分なら破棄して実行し直し、他は手順4で調べる。
4. 失敗、不一致、時間切れ、普段より明らかに遅い実行は、`update-dotfiles logs`と`sync-report.json`で原因を調べて対処し、自分で直せないものはWIにする。
   直るまでは今のバージョンで巡回を続け、診断と再開の条件をturnの出力に残す。
5. 反映で配布物の世代が変わると（Gitの更新の後の段で失敗した時も）、スーパーバイザーが交代させる。
   後任は読み込んだagent-toolkitと`atk serve versions`のバージョンが反映した公開と一致するかを確かめ、同期結果から再実行かユーザーへの問いかを決める。

## CI失敗とIssue・PR（`alerts`）

対象は、`atk config repos list`の登録のうち`process_loop`が有効で、このホストにローカルの作業ツリーがあるリポジトリとする。
各対象で、期日ごとに次のどちらか1回だけを実行する。

- Issue・PRの取り込みを有効にした（`github_issues: true`の）GitHubのリポジトリ: `atk wi check-alerts --periodic --target-repo <作業ツリー>`。
  CIの確認とIssue・PRの取り込みを1回で行う。
  「定期確認を省略しました」は照会の省略（30分の間隔判定かロックの競合）で、成功ではない。
  未確認として扱い、同じ期日の中では取り直さない。
- それ以外: `--periodic`を付けると取り込みが無効なリポジトリではCIの確認まで省かれるため、`atk wi check-alerts --target-repo <作業ツリー>`でCIだけを確かめる。

CI失敗のAWIは原因に合う担当（CI修正）へ、取り込んだIssue・PRはWIの処理へ回す。
結果は対象ごとに、確認済み（照会が成功した）・取得失敗・未確認（省略された）のどれかでturnの出力に残す。

## キューの再判定（`queue`）

`atk wi list`で、前回の再判定より後に増えた着手可能なAWI、回答が付いたUWI、期限を過ぎた冷却・延期の候補を確かめ、本スキル「選定」の基準で着手するか見送るかを決める。
急ぎ（`priority: urgent`）の新着はスーパーバイザーが期日を待たずに`urgent-`の行で渡すので、この期日では拾い残しだけを確かめる。

着手する候補が無かった時に限り、CIと同じ対象のうちGitHubのリポジトリで`atk review-audit pending --repo <owner>/<repo>`を実行し、出力をファイルへ保存する。
1件以上か取得に失敗したリポジトリは選定へ回し、`agent-toolkit:process-wi/references/review-audit.md`「オーケストレーターの手順」の`pending取得結果`へこの保存先（取得失敗なら`なし`）を渡して監査担当を起動する。
同じturnの選定では同じリポジトリの`pending`を取り直さない。

## 公開待ちと放置されたレーン（`publication`）

全所有分のレーン（`atk wi process-loop exec -- lane delete --list`）と各リポジトリのGitの事実から、統合済みで未公開の変更と、担当が終わったまま片付いていないレーンを確かめる。
公開待ちは本スキル「レーンの進め方」の公開の時機に照らして公開担当を起動するか待つかを決め、放置されたレーンは`agent-toolkit:process-loop/references/resource-recovery.md`で片付ける。

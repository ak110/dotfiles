---
name: merge-pr
user-invocable: false
description: 「PRをマージして」などの明示的な依頼を受けたとき、対象PRを検証し、マージ後のブランチ同期、CI確認、および必要なリリースの検収を完了させる
---

# PRマージの完遂手順

マージを任された担当が、検証済みのPRだけを取り込み、マージ後のブランチ・CI・リリースまで確かめて壊れた状態を残さないようにする。
明示的なマージの依頼か`release-dotfiles`の手順から受けたリリースPRを、マージ、統合先へのリリースの取り込み、リモートの検収まで進める。
状態の照会なら1回取得して報告する。
`gh`の引数の形式と取得できる項目は、操作の直前にヘルプで確かめる。
どの段で止まっても、本書「失敗時の対応」に従う。

## 手順

1. 対象PRを決める。
   PR番号かURLの指定があればそのPRを、無ければheadが`release/`で始まりbaseが`master`のopenなPRが1件だけの時にそのPRを対象とする。
   0件か複数なら番号かURLの指定を求めて停止する。
   headが`release/`で始まらないかbaseが`master`以外のPRは、状態を変えずに停止し、GitHubの既存の設定はそのまま保つ。
2. マージ前の確認事項を確かめる。
   1. `git fetch origin master <headのbranch>`の後、`origin/<headのbranch>`とPRの`headRefOid`が同じcommitを指すことを確かめ、この`headRefOid`を確認対象として保持する。
   2. PRがopenでdraftでなく、baseが`master`、headが`release/`で始まり、mergeableであることを確かめる。
      前提はリモートの状態だけとする。
   3. 対象PRに`event=pull_request`、`workflow=CI`、`name=statusline-version`のチェックが登録されるまで、`gh pr checks`のJSONを上限回数付きで繰り返し確かめる。
      数えるのは`pull_request`起点のチェックだけである（`push`起点の同名チェックの成功の後に、`pull_request`起点のチェックが遅れて登録される場合があるため）。
      観測結果と再検証手順は`docs/development/audit-records-project-environment.md`「.claude/skills/merge-pr/SKILL.md：マージ前の確認事項：2026年10月5日」にある。
   4. `gh pr checks --required --watch`で必須チェックの完了を待つ。
      成功の後、`headRefOid`が保持した値と一致したまま`mergeStateStatus=CLEAN`になるまで上限回数付きで待つ。
   5. 照会の途中でheadが変わったら直ちに停止する。
      待機の上限、照会の失敗、対象の不一致、チェックの失敗、headの変更、`CLEAN`以外の状態のどれかでも、マージせずに停止する。
3. 必須チェックを待つのと並行して、レビュー本文と行ごとのコメントを取得し、各指摘の妥当性をコードとエージェント向け文書に照らして判定する。
   妥当な指摘は`develop`への通常の変更として直して次の便に載せるか、先送りしてよい条件に当たるものだけをAWIとして登録する。
   release branchへ直接修正を積まない（直した内容は`develop`のCIを経て次の便の候補になる）。
   妥当でない指摘は登録せず、判断の根拠を報告に残す。
   全ての指摘の処置を終えてからマージへ進む。
   マージを止めるべき指摘（このPRの配布物に重大な不具合がある）なら、マージせずに停止し、修正を`develop`へ統合してから次の便か緊急便で作り直す。
4. マージする。
   永続データ（スキーマ・保存形式・移行）、認可・権限、公開・配布（リリース物、プラグイン・hook、外部公開）を変える場合と、それ以外でユーザーへの重大な影響が見込まれる場合は、確認対象の `headRefOid` に結び付けて次をマージ前に簡潔に示す。
   - マージ後に元へ戻す手段と戻せない影響
   - 問題を最初に検知する手段（CI・監視・ユーザーの画面など）
   - 残るリスク

   PR本文とマージ前確認の結果を再利用し、別の定型報告は作らない。
   対象外のPRには追加の記述を求めない。
   自ら修正し手順2から確認し直す時は、旧評価を流用せず新しいheadで評価し直す。
   この評価はCIや承認の代わりにしない。
   直前に`headRefOid`と`mergeStateStatus`を取り直し、確認対象のcommitと一致して`CLEAN`であることを確かめる（一致しなければ停止して報告する）。
   操作直前のhead OIDをアトミックな一致条件として渡し、明示的なマージコミットを作る。
   自動マージとマージ後のブランチ削除は指定せずに実行する。
   この一致条件を`gh`で保証できない場合はマージを見送る。
   マージのコマンドは1回だけ実行し、失敗したら再試行せずに理由と再開に必要な情報を報告する。
   コマンドが受け付けられたこととマージされたことは別に確かめ、PRの`state`が`MERGED`で`mergeCommit.oid`が取れることを照会して確かめる。
5. マージ後にリリースを統合先へ取り込む。
   1. `git fetch origin master`の後、PRの`mergeCommit.oid`と`origin/master`が一致することを確かめ、以降のGit操作は`origin/master`を基準にする。
   2. `git worktree list --porcelain`で`branch refs/heads/develop`を持つ統合先worktreeを探す。
      このホストに1件だけあれば、`atk lane merge-release`でその統合先へ`origin/master`の完全OIDを取り込む（引数は`--help`で確かめる）。
      取り込みは統合先の排他の中で行われ、レーンの統合を止めない。
      取り込んだcommitは次の通常の公開で`develop`へpushされる。
      統合先が無いか複数の時、統合先が未commitの変更か中断状態を持つ時、競合した時は、取り込まずに理由と`origin/master`の完全OIDを完了報告へ書き、オーケストレーターか次に統合先を持つ担当へ引き継ぐ。
      次の便は候補へ`master`を取り込んでから採番するため、取り込みが遅れてもリリースは止まらない。
   3. `origin/master`がrelease branchの先端を含むことを確かめてから、`git push origin --delete <headのbranch>`でrelease branchを削除する。
   4. マージコミットの完全OIDと一致する`master` pushのCIを特定して結果を確認する。
      release branchへのpushの同一試行で、共通CIの所有判定が必須ジョブと必要なステップの成功を確認した場合は、その再利用を含むCI成功を受理する。
      release branchで実行しないプラグインバージョン検査とstatusLine配布ジョブの完了・スキップは、再利用の失敗に数えない。
      `master`で必要なバージョン検査と配布は別に確かめる。
      所有判定は、共通jobをどのrunで実行するかを決める先行job`common-ci-owner`である（`docs/development/design-release-ci-ownership.md`）。
      それ以外は`master`側で全体を実行するため、結果を待つ。
      statusLineを含む場合は手順6で配布を検収する。
6. マージコミットの第一親との差分に`rust/claude-statusline/`の変更があれば、リリースを検収する（無ければ省く）。
   1. `origin/master`の完全OIDに対応する`Release statusLine`のrunを完全なdatabase IDで特定し、`prepare`ジョブが省かれずに実行されたrunの完了を待つ。
      `gate`以外の全ジョブが省かれたrunは対象外として次のrunを待ち、`prepare`の実行可否が決まるまで監視する。
      master CIの失敗でrun自体が作られない場合は本書「失敗時の対応」に従う。
   2. `Cargo.toml`のバージョンに対応する`statusline-v<version>`タグが`origin/master`を指すことを確かめる。
   3. GitHub Releaseがあり、`pytools/_internal/setup_statusline_binary.py`の`ASSET_NAME_POSIX`と`ASSET_NAME_WINDOWS`の名前の添付物があることを確かめる。
   4. 先に新しいバージョンが配布されていた場合は以前のバージョンへのlatestの巻き戻りがないことを確かめる。
      同じ`origin/master`の完全OIDに対応する結果だけを検収の対象とする。
7. マージ後に到着したレビューを1回だけ確かめる（GitHub Copilotのレビューはマージの後に遅れて届くことがある）。
   `atk review-audit pending --repo <OWNER>/<REPO>`の終了コードが0で、JSONの`reviews`と`threads`が取れて対象PRがどちらにも無ければ、取得を省く。
   それ以外（対象PRがある、終了コードが0以外、解析できない）は、対象PRのCopilotのレビュー本文とスレッドを1回取得し、取得、判定、GitHubへの記録、判定済みの記録は`agent-toolkit/skills/delegate/roles/copilot-review-audit.subagent.md`の「取得」から「判定済みの記録」に従って対象PRだけに行う。
   新しいレビューの要求と到着の待機はしない（未着分は次回以降の`agent-toolkit:atk-mode`の作業`process-wi`の選定工程の監査が取得する）。
   直すべき指摘は手順3と同じく分け、同じセッションで直す場合は`develop`への通常の変更とし、マージをやり直さず次の便で公開する。
8. セッションをこの後に終える場合（単回のprocess-wiと協調モードの終了直前）に限り、マージの後に同じセッションで`develop`へ加えた変更は、変更範囲のローカル検証を全て通してからpushし、CIのrunが起動したことを確かめた時点で公開工程を終える（CIの完了は待たない）。
   `master`は必須CIを通ったリリースbranchからだけ更新されるため、未検証の変更は`develop`に留まる。
   省いたCIのrunのURLを完了報告に書く。
   process-loopのオーケストレーターが起動した担当では、この変更を通常の公開単位として扱う。
9. 完了を判定する。
   - 手順5で`origin/master`がマージコミットを指し、release branchを削除し、マージ対象の必須CIと必要なリリースの検収が成功していること。
   - 手順5の取り込みが`merged_head`か`already_merged`を返したか、取り込まない理由と引継ぎ先を記録していること。
   - 手順7を1回行い、各指摘の分類と処置が決まっていること。

   合否はリモートの状態と取り込みの結果で判定し、`git status --short`の出力は現状の情報として添える。
   手順8の変更は、検収済みのマージの結果と分けて報告する。

返す報告に含める項目: 対象PRと確認したhead OID、マージコミットの完全OID、`origin/master`との一致、release branchの削除、統合先への取り込みの結果か引継ぎ先、必須CIとReleaseの検収結果、レビューの指摘の処置、`git status --short`。

## 失敗時の対応

- ローカル同期を見送る場合を除き、CIとリリース以外の工程が失敗したら、完了した外部の状態を保ったまま、失敗した工程、現在の外部の状態、runのURL、再開に必要な情報を報告して停止する。
  PRの作成やマージの再試行、auto-mergeの有効化、自動修復、自動ロールバックはしない。
- CIかリリースのrunが失敗したら、run全体の終了状態と失敗のログを確かめる。
  原因は`agent-basics:bugfix/references/ci-failures.md`「分類」と`agent-toolkit:publish-changes/references/ci.md`で分類する。
  ネットワーク障害、配布元のタイムアウト、レート制限、ランナー障害などの一時的な外因が疑われる時は、同資料に従って広域の障害を確かめたうえで、同じ原因について失敗したジョブを1回だけ再実行して検収を続ける。
- 再実行でも失敗した場合、初回のログで一時的な外因が疑われない場合、ログを取得できない場合は、元のrunの失敗を保ったまま上と同じ内容を報告して停止する。
- 必須CIの結果の所要時間の判定は`.claude/skills/develop-dotfiles/references/verification.md`「テストとCIの所要基準」に従う。

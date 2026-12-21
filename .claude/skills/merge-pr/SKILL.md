---
name: merge-pr
user-invocable: false
description: 「PRをマージして」などの明示的な依頼を受けたとき、対象PRを検証し、マージ後のブランチ同期、CI確認、および必要なリリースの検収を完了させる
---

# PRマージの完遂手順

守る結果: 検証済みのリリースPRだけを取り込み、マージ後のブランチ同期・CI・配布物検収まで完遂して不整合な公開状態を残さない。
明示的なマージの依頼か`release-dotfiles`の手順から受けたリリースPRを、マージ、統合先へのリリースの取り込み、リモートの検収まで進める。
状態の照会なら1回取得して報告する。
`gh`の引数の形式と取得できる項目は、操作の直前にヘルプで確かめる。
どの段で止まっても、本書「失敗時の対応」に従う。

## 手順

1. 対象PRを決める。
   PR番号かURLの指定があればそのPRを、なければheadが`release/`で始まりbaseが`master`のopenなPRが1件だけのときにそのPRを対象とする。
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
   5. 保持した`headRefOid`に対応するatk-launcherと（statuslineに差分があれば）statusLineのリリースが公開済みであることを確かめる。
      `uv run --frozen python scripts/release_dotfiles.py release-assets --head <保持したheadRefOid>`が終了0であれば公開済みである。
      `master`を追跡するホストはマージ直後から取り込んだソースに対応するリリースを名指しで取得し、なければ`update-dotfiles`の失敗にするためである。
      非0ならマージせずに停止し、`release-dotfiles`の工程4の対処に従う。
   6. 照会の途中でheadが変わったら直ちに停止する。
      待機の上限、照会の失敗、対象の不一致、チェックの失敗、リリースの未公開、headの変更、`CLEAN`以外の状態のどれかでも、マージせずに停止する。
3. 必須チェックを待つのと並行して、レビュー本文と行ごとのコメントを取得し、各指摘の妥当性をコードとエージェント向け文書に照らして判定する。
   妥当な指摘は`develop`への通常の変更として直して次の便に載せるか、先送りしてよい条件に当たるものだけをAWIとして登録する。
   未検収修正の混入を防ぐためrelease branchへは直接修正を積まず、`develop`へ統合してCIを経た次の便へ載せる。
   妥当でない指摘は登録せず、判断の根拠を報告に残す。
   すべての指摘の処置を終えてからマージへ進む。
   マージを止めるべき指摘（このPRの配布物に重大な不具合がある）なら、マージせずに停止し、修正を`develop`へ統合してから次の便か緊急便で作り直す。
4. マージする。
   永続データ（スキーマ・保存形式・移行）、認可・権限、公開・配布（リリース物、プラグイン・hook、外部公開）を変える場合と、それ以外でユーザーへの重大な影響が見込まれる場合は、確認対象の `headRefOid` に結び付けて次をマージ前に簡潔に示す。
   - マージ後に元へ戻す手段と戻せない影響
   - 問題を最初に検知する手段（CI・監視・ユーザーの画面など）
   - 残るリスク

   二重記述の手間を防ぐためPR本文とマージ前確認の結果を再利用し、別の定型報告は作らない。
   不要な記述負担を防ぐため対象外のPRには追加の記述を求めず、そのまま通常の手順を進める。
   自ら修正し手順2から確認し直すときは、変更後の退行見逃しを防ぐため旧評価を流用せず新しいheadで評価し直す。
   未検証や無認可のマージを防ぐためこの評価はCIや承認の代わりにせず、必須チェックと認可は別途満たす。
   直前に`headRefOid`と`mergeStateStatus`を取り直し、確認対象のcommitと一致して`CLEAN`であることを確かめる（一致しなければ停止して報告する）。
   リリースPRでは、同じ時点で`release-dotfiles`「手順」の工程1の既知の退行の確認を候補の完全OIDでやり直し、該当すればマージを止める指摘と同じに扱う。
   操作直前のhead OIDをアトミックな一致条件として渡し、明示的なマージコミットを作る。
   自動マージとマージ後のブランチ削除は指定せずに実行する。
   この一致条件を`gh`で保証できない場合はマージを見送る。
   二重マージや意図しない状態変更を防ぐためマージコマンドは1回だけ実行し、失敗時は機械的に再実行せず先にPRと宛先の状態を照会する。
   コマンドが受け付けられたこととマージされたことは別に確かめ、PRの`state`が`MERGED`で`mergeCommit.oid`が取れることを照会して確かめる。
   失敗や結果の不明では、まずPRと宛先の状態を照会し、マージ済みなら手順5へ進む。
   未適用で、失敗の原因が解消し、同じhead OIDと宛先、現行の必須チェックの成功、認可を確かめ直せたときだけ、同じアトミックな一致条件で1回発行し直してよい。
   確かめ直せないときは、理由と再開に必要な情報を報告する。
5. マージ後にリリースを統合先へ取り込む。
   1. `git fetch origin master`の後、PRの`mergeCommit.oid`と`origin/master`が一致することを確かめ、以降のGit操作は`origin/master`を基準にする。
   2. `git worktree list --porcelain`で`branch refs/heads/develop`を持つ統合先worktreeを探す。
      統合先が1件なら `git fetch origin develop` で取得した `origin/develop` の完全OIDを記録する。
      起動時に取り込みの許可の条件（取り込んでよい上流のOIDと、含めてよい統合を載せた統合先HEADのOID）を受けたときは、記録したOIDが上流のOIDと一致し、統合先HEADが指定のOIDと一致することを確かめ、違えば取り込みと`develop`の公開を止めて返す。
      常駐が起動した定時便では、ここで`.claude/skills/release-dotfiles/scheduled.md`「developへの取り込みの許可」の照合をし、通ったOIDを受けた条件として扱う。
      リリースのPRなら、取り込みの前にそのOIDでstatuslineの版を照合する（`release-dotfiles`の工程2の照合の2回目）。
      `BASE_SHA=<release branchの元にした候補の完全OID> CURRENT_SHA=<照合するOID> uv run --frozen python scripts/check_statusline_version.py`を実行し、終了0のときだけ取り込みへ進む。
      照合するOIDは記録したOIDとし、含めてよい統合を載せた統合先HEADのOIDを受けたときはそのOIDとする。
      候補の完全OIDは`release-dotfiles`の工程6が渡した値を使い、停止の返却と再開へも同じ値を引き継ぐ。
      渡されない直接の依頼では、第二親から第一親をたどり、`release_dotfiles.py prepare`が作るcommit（`chore(release): <名前>の便を採番する`と`Merge <12桁> into release`）を除いた最初のcommitを候補とし、推定した値と報告に書く。
      終了1と終了2のどちらでも、取り込みと`develop`の公開だけを保留し、手順5.3・5.4と手順6の`master`の検収は続ける。
      保留の報告先は依頼者（委譲されたときは委譲元、直接の依頼ではユーザー）で、`master`側の結果と分けて返す。
      - 終了1（原因の分け方は`release-dotfiles`の工程2）: 比較先のOID、候補の版、診断、差分のファイルを添えて`develop`の版上げを手配する。
        委譲されたときは委譲元へ返し、直接の依頼では自分が通常の統合の経路で版上げを入れる（認可がなければ版上げと取り込みだけを止め、診断を添えてユーザーへ報告する）。
        CI jobではないので存在しないrun・jobを待たず、この照合の出力を入力にする。
        版上げが`origin/develop`へ入ったら再開する。
      - 終了2（前提の操作の失敗）: 標準エラーの失敗した操作を直してから同じ照合をやり直す（直せなければ診断を添えて報告する）。
      再開したときは`origin/develop`を取り直し、新しい完全OIDで照合し直してから使う。
      照合が通ったOIDだけを、`atk lane merge-release` の `--upstream-head` へ渡し、確認した `origin/master` の完全OIDを `--release-head` で渡す。
      CLIは排他の中で公開済みの上流へfast-forwardしてから取り込むため、遅れは解消し、未公開の変更の上には取り込まない。
      委譲元が同じpushに含めてよいと起動時に認めた未pushの統合を統合先が載せているときは、そのHEADの完全OIDを `--accepted-head` で渡す（HEADが一致し上流がその祖先のときだけ、その上へ取り込む）。
      この場合も、未公開OIDでの待機空振りを防ぐためpush前に待つCIと直前照合のOIDは `--upstream-head` の上流OIDとする。
      同じ担当が、返った `merged_head` を公開の記録へ直ちに保存して候補に固定し、`agent-toolkit:publish-changes` の認可・差分・検証の条件をこのOIDで満たしてから公開する。
      未検証差分の混入を防ぐため検証中にローカルの `develop` が進んでも候補は差し替えず、固定した候補OIDを公開する。
      `develop` のCIは同じconcurrency groupで先行のrunを取り消すため（`agent-toolkit:publish-changes/SKILL.md`「CIの待機」の末尾）、pushの前に `--upstream-head` のOIDの `develop` push CIを `atk run-script wait-ci` の `--wait-sha` で完了まで待つ。
      そのCIが失敗で終わったら取り込みをpushせず、失敗したrunを添えて下の停止と同じ形で依頼者へ返す。
      直前に上流を再取得し、記録したOIDから進んでいなければ `git push --dry-run --porcelain origin <merged_head>:refs/heads/develop` で宛先を確認し、他者の更新消失を防ぐため強制更新なしで同じrefspecを送る。
      取り込み済みで候補と上流が同じ場合はpushせず、そのOIDのCIを照会する。
      成功したpushは同じ公開先・`develop` push・完全OIDのCIで起動を確かめ、runと検収結果を `master` の結果と分けて返す。
      統合先がないか、未公開の変更・未commitの変更・中断状態・競合があるか、statuslineの照合が通らないか、上流が進んだか、公開の条件を満たせない場合は、その工程を止める。
      履歴破壊を防ぐため競合時に残すのは公開済み上流へのfast-forwardまでとし、巻き戻しや強制pushは行わず停止理由を返す。
      `master` と公開済み `develop` のOID、取得した候補OID、停止理由と再開条件を依頼者に返す。
      二重手配による競合を防ぐため、委譲元がオーケストレーターなら再開やCI修正の手配はオーケストレーターへ委ねてこの担当は自分で手配しない（直接依頼時は担当自身が扱う）。
      完了済み工程の重複実行を防ぐため、再開は記録した候補で未完了の工程から行う。
      未公開のローカル変更は通常の公開条件を満たしてから扱い、上流の前進時は候補を保持して通常のレーンで最新の上流を統合し、再検証した完全OIDで公開する。
   3. `origin/master`がrelease branchの先端を含むことを確かめてから、`git push origin --delete <headのbranch>`でrelease branchを削除する。
   4. マージコミットの完全OIDと一致する`master` pushのCIを特定して結果を確認する。
      release branchへのpushの同一試行で、共通CIの所有判定が必須ジョブと必要なステップの成功を確認した場合は、その再利用を含むCI成功を受理する。
      対象外ジョブによる誤不合格を防ぐため、release branchで実行しないプラグインバージョン検査の完了・スキップとstatusLine配布ジョブの成功・スキップは再利用の失敗に数えない。
      `master`で必要なバージョン検査は別に確かめる。
      この`master` pushのCI成功を受けて起動した`release-atk-launcher.yaml`のrunが失敗したときは、本書「失敗時の対応」に従って失敗job・stepのログを確認する。
      未公開・配布物不足の診断が出たら、対象タグの公開状態と添付を一度確かめ、該当するrelease branchの公開結果を手順2の5と照合する。
      checkoutや`gh release view`の失敗だけでは不足と判定しない。
      二重公開による配布物破損を防ぐため、確認できた失敗か原因未確認として記録し、実物の不足を確かめないまま再公開は行わない。
      所有判定は、共通jobをどのrunで実行するかを決める先行job`common-ci-owner`である（`docs/development/design-release.md`「必須checkとCIの実処理所有権」）。
      それ以外は`master`側で全体を実行するため、結果を待つ。
      statusLineを含む場合は手順6で配布を検収する。
6. マージコミットの第一親との差分に`rust/claude-statusline/`の変更があれば、リリースを検収する（なければ省く）。
   リリースはrelease branchのCIの成功を受けてマージ前に公開されており（手順2の5）、`master`へのpushでは作り直されない。
   1. `Cargo.toml`のバージョンに対応する`statusline-v<version>`タグが、release branchの先端（マージコミットの第二親）を指し、`origin/master`がそれを含むことを確かめる。
   2. GitHub Releaseが下書きでもプレリリースでもなく、`pytools/_internal/setup_statusline_binary.py`の`ASSET_NAME_POSIX`と`ASSET_NAME_WINDOWS`の名前の添付物があることを確かめる。
      同じマージコミットに対応する結果だけを検収の対象とする。
7. マージ後に到着したレビューを1回だけ確かめる（GitHub Copilotのレビューはマージの後に遅れて届くことがある）。
   `atk review-audit pending --repo <OWNER>/<REPO>`は、エージェントの環境ではJSONを保存し、標準出力には「保存先:」の行と件数の`counts`だけを表示する（標準出力をファイルへ書き出しても配列は入らない）。
   - 終了コードが0で、表示の`counts.reviews`と`counts.threads`がどちらも0なら、取得を省く。
   - どちらかが1以上なら、「保存先:」が指すJSONの`reviews`と`threads`に対象PRがあるかを確かめ、なければ取得を省く。
   - それ以外（対象PRがある、終了コードが0以外、表示や保存先のJSONを解析できない）は、対象PRのCopilotのレビュー本文とスレッドを1回取得する。
     取得、判定、GitHubへの記録、判定済みの記録は`agent-toolkit/skills/delegate/roles/copilot-review-audit.subagent.md`の「取得」から「判定済みの記録」に従って対象PRだけに行う。
   公開完了の遅延を防ぐため新しいレビュー要求や到着待機は行わず、未着分は次回以降の`process-wi`選定工程の監査で回収する。
   直すべき指摘は手順3と同じく分け、同じセッションで直す場合は`develop`への通常の変更とし、マージをやり直さず次の便で公開する。
8. マージの後に同じセッションで`develop`へ加えた変更は、変更範囲のローカル検証をすべて通してからpushする。
   同じ担当がそのpushのCIの完了まで待って検収し、runのURLと結果を完了報告に書く。
   process-loopのオーケストレーターが起動した担当では、この変更を通常の公開単位として扱う。
9. 完了を判定する。
   - 手順5で`origin/master`がマージコミットを指し、release branchを削除し、マージ対象の必須CIと必要なリリースの検収が成功していること。
   - 手順5の取り込みが `merged_head` を返し、そのOIDを `origin/develop` へ公開してCIの起動と結果を照合していること。
     続行不能なら公開済みの `master` と `develop` の未完了を分け、止まった工程と再開条件・担当を記録する。
   - 手順7を1回行い、各指摘の分類と処置が決まっていること。

   合否はリモートの状態と取り込みの結果で判定し、`git status --short`の出力は現状の情報として添える。
   手順8の変更は、検収済みのマージの結果と分けて報告する。

返す報告には、対象PRと確認したhead OID、マージコミットの完全OID、`origin/master`との一致、release branchの削除、統合先への取り込みを含める。
あわせて、`develop` の公開OIDとCIのrun・結果（未完了なら再開条件と担当）、必須CIとReleaseの検収結果、レビューの指摘の処置、`git status --short`を含める。

## 失敗時の対応

- 手順5.2の取り込みの保留（statuslineの照合の終了1・2と、取り込みの工程を止める条件）は、手順5.2に従って`develop`側だけを止め、`master`側の検収を続ける。
  照合はCI jobではないため、runのURLは求めず照合の出力を添える。
- ローカル同期を見送る場合と手順5.2の保留を除き、CIとリリース以外の工程が失敗したら、完了した外部の状態を保ったまま、失敗した工程、現在の外部の状態、runのURL、再開に必要な情報を報告して停止する。
  意図しない公開や履歴破壊を防ぐため、手順4の再確認なしの自動再試行・auto-merge有効化・自動修復・自動ロールバックは行わず状態を保って報告する。
- CIかリリースのrunが失敗したら、run全体の終了状態と失敗ログを確かめ、`agent-basics:bugfix/references/prevention-and-ci.md`「分類」と`agent-toolkit:publish-changes`「CI失敗の証拠と対処」で分類する。
  一時的な外因が疑われるときは`agent-basics:bugfix/references/prevention-and-ci.md`「再実行と広域の障害」に従って広域障害を確かめる。
  そのうえで、同じ原因について失敗したジョブを1回だけ再実行して検収を続ける。
- 再実行でも失敗した場合、初回のログで一時的な外因が疑われない場合、ログを取得できない場合は、元のrunの失敗を保ったまま上と同じ内容を報告して停止する。
- 必須CIの結果の所要時間の判定は`.claude/skills/develop-dotfiles/SKILL.md`「テストとCIの所要基準」に従う。

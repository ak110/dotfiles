---
name: merge-pr
user-invocable: false
description: 「PRをマージして」などの明示的な依頼を受けたとき、対象PRを検証し、マージ後のブランチ同期、CI確認、および必要なリリースの検収を完了させる
---

# PRマージの完遂手順

守る結果: 検証済みのPRだけを取り込み、マージ後のブランチ同期・CI・配布物検収まで完遂して不整合な公開状態を残さない。
明示的なマージの依頼か`release-dotfiles`の手順から受けたPRを、マージ、統合先への取り込み、リモートの検収まで進める。
本書の「リリースPR」はheadが`release/`で始まりbaseが`master`のPRを指し、手順2の3・5と手順5・6はリリースPRだけに行う。
状態の照会なら1回取得して報告する。
`gh`の引数の形式と取得できる項目は、操作の直前にヘルプで確かめる。
どの段で止まっても、本書「失敗時の対応」に従う。

## 手順

1. 対象PRを決める。
   PR番号かURLの指定があればそのPRを対象とする。
   指定がなければ、openなリリースPRだけを候補とし、複数ある時は会話・WI・便の記録から特定する。
   それでも複数残る時だけ番号かURLを尋ね、候補がなければその結果を報告して終える。
   GitHubの既存の設定はそのまま保つ。
2. マージ前の確認事項を確かめる。
   1. `git fetch origin <baseのbranch> <headのbranch>`の後、`origin/<headのbranch>`とPRの`headRefOid`が同じcommitを指すことを確かめ、この`headRefOid`を確認対象として保持する。
   2. PRがopenでdraftでなく、mergeableであることと、baseとheadが対象としたPRのとおりであることを確かめる。
      前提はリモートの状態だけとする。
   3. 対象PRに`event=pull_request`、`workflow=CI`、`name=statusline-version`のチェックが登録されるまで、`gh pr checks`のJSONを上限回数付きで繰り返し確かめる。
      数えるのは`pull_request`起点のチェックだけである（`push`起点の同名チェックの成功の後に、`pull_request`起点のチェックが遅れて登録される場合があるため）。
      観測結果と再検証手順は`docs/development/audit-records-project-environment.md`「.claude/skills/merge-pr/SKILL.md：マージ前の確認事項：2026年10月5日」にある。
   4. `gh pr checks --required --watch`で必須チェックの完了を待つ。
      成功の後、`headRefOid`が保持した値と一致したまま`mergeStateStatus=CLEAN`になるまで上限回数付きで待つ。
   5. 保持した`headRefOid`に対応するatk-launcherと（statuslineに差分があれば）statusLineのリリースが公開済みであることを確かめる。
      `uv run --frozen python scripts/release_dotfiles.py release-assets --head <保持したheadRefOid>`が終了0であれば公開済みである。
      理由は`release-dotfiles`の工程4にある。
      非0ならマージせずに停止し、`release-dotfiles`の工程4の対処に従う。
   6. 照会の途中でheadが変わったら直ちに停止する。
      待機の上限、照会の失敗、対象の不一致、チェックの失敗、リリースの未公開、headの変更、`CLEAN`以外の状態のどれかでも、マージせずに停止する。
3. 必須チェックを待つのと並行して、レビュー本文と行ごとのコメントを取得し、各指摘の妥当性をコードとエージェント向け文書に照らして判定する。
   ほかのPRでは、差分も読み、妥当な指摘をそのheadのbranchで直して手順2から確かめ直す。
   リリースPRでは、妥当な指摘を`develop`への通常の変更として直して次の便に載せ、release branchへ直接修正を積まない（理由は`release-dotfiles`の工程4）。
   先送りしてよい条件に当たるものだけをAWIとして登録する。
   妥当でない指摘は登録せず、判断の根拠を報告に残す。
   すべての指摘の処置を終えてからマージへ進む。
   リリースPRにマージを止めるべき指摘（このPRの配布物に重大な不具合がある）がある時は、マージせずに停止し、修正を`develop`へ取り込んでから次の便か緊急便で作り直す。
4. マージする。
   永続データ（スキーマ・保存形式・移行）、認可・権限、公開・配布（リリース物、プラグイン・hook、外部公開）を変えるか、ユーザーへの重大な影響が見込まれるPRでは、次をマージ前に短く示す。
   確認対象の `headRefOid` に結び付け、元へ戻す手段と戻せない影響、問題を最初に検知する手段、残るリスクを書く（PR本文と確認の結果を再利用し、対象外のPRには求めない）。
   この評価はCIや承認の代わりにせず、headが変わったら新しいheadで評価し直す。
   直前に`headRefOid`と`mergeStateStatus`を取り直し、確認対象のcommitと一致して`CLEAN`であることを確かめる（一致しなければ停止して報告する）。
   リリースPRでは、同じ時点で`release-dotfiles`「手順」の工程1の既知の退行の確認を候補の完全OIDでやり直し、該当すればマージを止める指摘と同じに扱う。
   操作直前のhead OIDをアトミックな一致条件として渡し、明示的なマージコミットを1回だけ作る（一致条件を`gh`で保証できない場合は見送り、自動マージとbranch削除は指定しない）。
   コマンドの受付とマージの成立は別で、PRの`state`が`MERGED`で`mergeCommit.oid`が取れることを照会して確かめる。
   失敗や結果の不明では、先にPRと宛先の状態を照会する。
   未適用で、原因が解消し、同じhead OIDと宛先、必須チェックの成功、認可を確かめ直せたときだけ、同じ一致条件で1回発行し直してよい。
   確かめ直せないときは、理由と再開に必要な情報を報告する。
   マージ後は、リリースPRなら手順5へ進む。
   ほかのPRなら、宛先のbranchが`mergeCommit.oid`を含むことと、そのpushのCIの結果を確かめて手順7へ進む。
5. マージ後にリリースを統合先へ取り込む。
   1. `git fetch origin master`の後、PRの`mergeCommit.oid`と`origin/master`が一致することを確かめ、以降のGit操作は`origin/master`を基準にする。
   2. リリースのcommitを`develop`へ戻して公開する。
      統合先は`git worktree list --porcelain`の`branch refs/heads/develop`のworktree、上流は`git fetch origin develop`の直後の`origin/develop`とし、完全OIDを記録する。
      - 許可の範囲: 起動時に取り込みの許可の条件（上流のOIDと、含めてよい取り込みを載せた統合先HEADのOID）を受けたら、今の値と一致することを確かめる。
        常駐が起動した定時便では、`.claude/skills/release-dotfiles/scheduled.md`「developへの取り込みの許可」の照合を通ったOIDを、受けた条件として扱う。
      - statuslineの版: 次の終了0を確かめる（`release-dotfiles`の工程2の照合の2回目）。

        ```sh
        BASE_SHA=<release branchの元にした候補の完全OID> CURRENT_SHA=<取り込む側の完全OID> uv run --frozen python scripts/check_statusline_version.py
        ```

        取り込む側は上流とし、含めてよい統合先HEADがあればそのOIDとする。
        候補のOIDは`release-dotfiles`の工程6が渡す。
        渡されない直接の依頼では、第二親から第一親をたどり、`release_dotfiles.py prepare`が作るcommit（`chore(release): <名前>の便を採番する`と`Merge <12桁> into release`）を除いた最初のcommitと推定し、推定したことを報告に書く。
      - 取り込み: `atk run-script merge-release`へ、上流を`--upstream-head`、確認した`origin/master`を`--release-head`で渡し、含めてよい統合先HEADがあれば`--accepted-head`も渡す。
        返った`merged_head`を記録して候補に固定し、`develop`がさらに進んでも差し替えない。
        `agent-toolkit:publish-changes`の認可・差分・検証の条件はこのOIDで満たす。
      - push: `develop`のCIは同じconcurrency groupで先行のrunを取り消すため、先に上流のOIDのpush CIを`atk run-script wait-ci`の`--wait-sha`で完了まで待つ（失敗したらpushしない）。
        上流を再取得して進んでいなければ、`git push --dry-run --porcelain origin <merged_head>:refs/heads/develop`で宛先を確かめ、強制なしで同じrefspecを送る。
        取り込み済みで候補と上流が同じならpushせず、そのOIDのCIを照会する。
        CIの結果は`master`の結果と分けて返す。

      統合先の不在・許可・版の照合・競合・未commitか未公開の変更・中断状態・上流の前進・公開の条件のどれかで進めない時は、`develop`への取り込みと公開だけを止め、`master`側の検収（手順5の3・4と手順6）は続ける。
      巻き戻しと強制pushはしない。
      `master`と`origin/develop`と`merged_head`のOID、止まった理由、照合の出力、再開条件を依頼者（委譲されたときは委譲元）へ返す。
      版上げや再開・CI修正の手配は、委譲元がオーケストレーターならそこへ任せ、直接の依頼では自分で行う（照合の終了1の原因の分け方は`release-dotfiles`の工程2と同じ。終了2は標準エラーが示す失敗した操作を直す）。
      再開では、上流を取り直して照合し直し、記録した候補で未完了の工程から進める（上流が進んだ時は、通常のレーンで最新の上流を取り込み、再検証したOIDで公開する）。
   3. `origin/master`がrelease branchの先端を含むことを確かめてから、`git push origin --delete <headのbranch>`でrelease branchを削除する。
   4. マージコミットの完全OIDと一致する`master` pushのCIの結果を確かめる。
      release branchのCIの再利用（`common-ci-owner`の判定。`docs/development/design-release.md`「必須checkとCIの実処理所有権」）を含む成功を受理し、対象外でスキップしたジョブを失敗に数えない。
      `master`で必要なプラグインのバージョン検査は別に確かめる。
      この成功を受けて起動した`release-atk-launcher.yaml`のrunが失敗したら、ログを読み、タグの公開状態と添付を一度確かめる。
      実物の不足を確かめないまま再公開しない（二重公開は配布物を壊す）。
6. マージコミットの第一親との差分に`rust/claude-statusline/`の変更があれば、リリースを検収する（なければ省く）。
   リリースはrelease branchのCIの成功を受けてマージ前に公開されており（手順2の5）、`master`へのpushでは作り直されない。
   1. `Cargo.toml`のバージョンに対応する`statusline-v<version>`タグが、release branchの先端（マージコミットの第二親）を指し、`origin/master`がそれを含むことを確かめる。
   2. GitHub Releaseが下書きでもプレリリースでもなく、`pytools/_internal/setup_statusline_binary.py`の`ASSET_NAME_POSIX`と`ASSET_NAME_WINDOWS`の名前の添付物があることを確かめる。
      同じマージコミットに対応する結果だけを検収の対象とする。
7. マージの後に同じセッションで加えた変更は、変更範囲のローカル検証をすべて通してからpushする。
   同じ担当がそのpushのCIの完了まで待って検収し、runのURLと結果を完了報告に書く。
   process-loopのオーケストレーターが起動した担当では、この変更を通常の公開単位として扱う。
8. 完了を判定する。
   - リリースPRでは、手順5で`origin/master`がマージコミットを指し、release branchを削除し、マージ対象の必須CIと必要なリリースの検収が成功していること。
     ほかのPRでは、宛先のbranchがマージコミットを含み、宛先のpushのCIが成功していること。
   - リリースPRでは、手順5の取り込みが `merged_head` を返し、そのOIDを `origin/develop` へ公開してCIの起動と結果を照合していること。
     続行不能なら公開済みの `master` と `develop` の未完了を分け、止まった工程と再開条件・担当を記録する。
   - 手順3で取得した各指摘の処置が決まっていること（マージ後に届いたレビューは、次の`process-wi`の選定時の監査が回収する）。

   合否はリモートの状態と取り込みの結果で判定し、`git status --short`の出力は現状の情報として添える。
   手順7の変更は、検収済みのマージの結果と分けて報告する。

返す報告には、行った手順に応じて、対象PRと確認したhead OID、マージコミットの完全OID、宛先のbranchとの一致、release branchの削除、統合先への取り込みを含める。
あわせて、`develop` の公開OIDとCIのrun・結果（未完了なら再開条件と担当）、必須CIとReleaseの検収結果、レビューの指摘の処置、`git status --short`を含める。

## 失敗時の対応

- CIとリリース以外の工程が失敗したら（ローカル同期の見送りと手順5の2の保留を除く）、完了した外部の状態を保ったまま、失敗した工程、現在の外部の状態、runのURL、再開に必要な情報を報告して停止する。
  自動再試行・auto-merge有効化・自動修復・自動ロールバックは行わない。
- CIかリリースのrunが失敗したら、run全体の終了状態と失敗ログを確かめ、`agent-basics:bugfix/references/prevention-and-ci.md`「分類」と`agent-toolkit:publish-changes`「CI失敗の証拠と対処」で分類する。
  失敗した試験がPRの変更と無関係なら、同書「試験の成否が揺れた時の扱い」に従う。
  一時的な外因が疑われるときは`agent-basics:bugfix/references/prevention-and-ci.md`「再実行と広域の障害」に従って広域障害を確かめる。
  そのうえで、同じ原因について失敗したジョブを1回だけ再実行して検収を続ける。
- 再実行でも失敗した場合、初回のログで一時的な外因が疑われず、PRの変更と無関係な試験の失敗でもない場合、ログを取得できない場合は、元のrunの失敗を保ったまま上と同じ内容を報告して停止する。
- 必須CIの結果の所要時間の判定は`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」に従う。

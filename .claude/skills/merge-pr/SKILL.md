---
name: merge-pr
user-invocable: false
description: 「PRをマージして」などの明示的な依頼を受けたとき、対象PRを検証し、マージ後のブランチ同期、CI確認、および必要なリリースの検収を完了させる
---

# PRマージの完遂手順

守る結果: 検証済みのPRだけを取り込み、マージ後のブランチ同期・CI・配布物検収まで完遂して不整合な公開状態を残さない。
本書の「リリースPR」はheadが`release/`で始まりbaseが`master`のPRを指し、手順2の3・5・6と手順5・6はリリースPRだけに行う。
状態の照会なら1回取得して報告する。
どの段で止まっても、本書「失敗時の対応」に従う。

## 手順

1. 対象PRを決める。
   PR番号かURLの指定があればそのPRを対象とする。
   指定がなければ、openなリリースPRだけを候補とし、複数ある時は会話・WI・便の記録から特定する。
   それでも複数残る時だけ番号かURLを尋ね、候補がなければその結果を報告して終える。
   GitHubの既存の設定はそのまま保つ。
2. マージ前の確認事項を確かめる。
   1. `git fetch origin <baseのブランチ> <headのブランチ>`の後、`origin/<headのブランチ>`とPRの`headRefOid`が同じコミットを指すことを確かめ、この`headRefOid`を確認対象として保持する。
   2. PRがopenでdraftでなく、mergeableであることと、baseとheadが対象としたPRのとおりであることを確かめる。
      前提はリモートの状態だけとする。
   3. 対象PRに`event=pull_request`、`workflow=CI`、`name=plugin-version`のチェックが登録されるまで、`gh pr checks`のJSONを上限回数付きで繰り返し確かめる。
      数えるのは`pull_request`起点のチェックだけである（`push`起点の同名チェックの成功の後に、`pull_request`起点のチェックが遅れて登録される場合があるため）。
      観測結果と再検証手順は`docs/development/audit-records-project-environment.md`「.claude/skills/merge-pr/SKILL.md：マージ前の確認事項：2026年10月5日」にある。
   4. `gh pr checks --required --watch`で必須チェックの完了を待つ。
      成功の後、`headRefOid`が保持した値と一致したまま`mergeStateStatus=CLEAN`になるまで上限回数付きで待つ。
   5. 保持した`headRefOid`に対応するatk-launcherとstatusLineのリリースが公開済みであることを確かめる。
      `uv run --frozen python scripts/release_dotfiles.py release-assets --head <保持したheadRefOid>`が終了0であれば公開済みである。
      非0ならマージせずに、`release-dotfiles`の工程4の対処に従う（リリースのrunが失敗していれば、本書「失敗時の対応」のCIの項目で決める）。
   6. 変更を作った担当が頼んだ案内が、PRの本文の冒頭に全部載っていることを確かめる。
      `uv run --frozen python scripts/release_dotfiles.py notices --pr <PRのURL>`が終了0なら載っている。
      終了1なら、`missing`の案内をそのままの文で最初の章の前に足し、確かめ直す。
      `release-dotfiles`の工程5の条件で直したか外した案内だけが`missing`に残る時は、理由を報告に書いて進む。
   7. 照会の途中でheadが変わったら直ちに停止する。
      待機の上限、照会の失敗、対象の不一致、headの変更、`CLEAN`以外の状態のどれかでも、マージせずに停止する。
      チェックかリリースのrunが失敗した時は、マージへ進まず、本書「失敗時の対応」のCIの項目で、直して続けるか止まるかを決める。
3. 必須チェックを待つのと並行して、レビュー本文と行ごとのコメントを取得し、各指摘の妥当性をコードとエージェント向け文書に照らして判定する。
   ほかのPRでは、差分も読み、妥当な指摘をそのheadのブランチで直して手順2から確かめ直す。
   リリースPRでは、妥当な指摘を`develop`への通常の変更として直して次の便に載せ、リリースブランチへ直接修正を積まない（理由は`release-dotfiles`の工程4）。
   先送りしてよい条件に当たるものだけをAWIとして登録する。
   妥当でない指摘は登録せず、判断の根拠を報告に残す。
   すべての指摘の処置を終えてからマージへ進む。
   リリースPRにマージを止めるべき指摘（このPRの配布物に重大な不具合がある）がある時は、マージせずに停止し、修正を`develop`へ取り込んでから次の便か緊急便で作り直す。
4. マージする。
   永続データ（スキーマ・保存形式・移行）、認可・権限、公開・配布（リリース物、プラグイン・フック、外部公開）を変えるか、ユーザーへの重大な影響が見込まれるPRでは、次をマージ前に短く示す。
   確認対象の `headRefOid` に結び付け、元へ戻す手段と戻せない影響、問題を最初に検知する手段、残るリスクを書く（PR本文と確認の結果を再利用する）。
   この評価はCIや承認の代わりにせず、headが変わったら新しいheadで評価し直す。
   直前に`headRefOid`と`mergeStateStatus`を取り直し、確認対象のコミットと一致して`CLEAN`であることを確かめる（一致しなければ停止して報告する）。
   リリースPRでは、同じ時点で`release-dotfiles`「手順」の工程1の既知の退行の確認を候補の完全OIDでやり直し、該当すればマージを止める指摘と同じに扱う。
   候補のOIDは`release-dotfiles`の工程6が渡す。
   渡されない直接の依頼では、確認対象の`headRefOid`から第一親をたどり、`release_dotfiles.py prepare`が作ったコミットを除いた最初のコミットと推定し、推定したことを報告に書く。
   除くコミットの件名は、`chore(release): <名前>の便を採番する`と`Merge <12桁> into release`である。
   操作直前のhead OIDをアトミックな一致条件として渡し、明示的なマージコミットを1回だけ作る（一致条件を`gh`で保証できない場合は見送り、自動マージとブランチ削除は指定しない）。
   コマンドの受付とマージの成立は別で、PRの`state`が`MERGED`で`mergeCommit.oid`が取れることを照会して確かめる。
   失敗や結果の不明では、先にPRと宛先の状態を照会する。
   未適用で、原因が解消し、同じhead OIDと宛先、必須チェックの成功、認可を確かめ直せたときだけ、同じ一致条件で1回発行し直してよい。
   確かめ直せないときは、理由と再開に必要な情報を報告する。
   マージ後は、リリースPRなら手順5へ進む。
   ほかのPRなら、宛先のブランチが`mergeCommit.oid`を含むことと、そのプッシュのCIの結果を確かめて手順7へ進む。
5. マージ後にリリースを統合先へ取り込む。
   1. `git fetch origin master`の後、PRの`mergeCommit.oid`と`origin/master`が一致することを確かめ、以降のGit操作は`origin/master`を基準にする。
   2. リリースのコミットを`develop`へ戻して公開する。
      統合先は`git worktree list --porcelain`の`branch refs/heads/develop`のworktree、上流は`git fetch origin develop`の直後の`origin/develop`とし、完全OIDを記録する。
      - 範囲: 統合先が上流より先行しているか分岐していれば、取り込まずに返す。
        依頼者が先行分を含めると決めて統合先HEADの完全OIDを渡した時だけ、今の値と一致することを確かめて進める。
      - 取り込み: `atk run-script merge-release`へ、上流を`--upstream-head`、確認した`origin/master`を`--release-head`で渡し、含めてよい統合先HEADを受けていれば`--accepted-head`も渡す。
        返った`merged_head`を記録して候補に固定し、`develop`がさらに進んでも差し替えない。
        `agent-toolkit:publish-changes`の認可・差分・検証の条件はこのOIDで満たす。
      - push: `develop`のCIは同じconcurrency groupで先行のrunを取り消すため、先に上流のOIDのプッシュ時のCIを`atk run-script wait-ci`の`--wait-sha`で完了まで待つ（失敗したらプッシュしない）。
        上流を再取得して進んでいなければ、`git push --dry-run --porcelain origin <merged_head>:refs/heads/develop`で宛先を確かめ、強制なしで同じrefspecを送る。
        取り込み済みで候補と上流が同じならプッシュせず、そのOIDのCIを照会する。
        CIの結果は`master`の結果と分けて返す。
        戻しのすぐ後にマージキューが候補を入れると、戻しのCIは取り消されるので、待つ時は`--follow-cancelled`を付け、後のコミットの成功で代える。

      統合先の不在・先行・分岐・競合・未コミットか未公開の変更・中断状態・上流の前進・公開の条件のどれかで進めない時は、`develop`への取り込みと公開だけを止め、`master`側の検収（手順5の3・4と手順6）は続ける。
      巻き戻しと強制プッシュはしない。
      `master`と`origin/develop`と`merged_head`のOID、止まった理由、再開条件を依頼者（委譲されたときは委譲元）へ返す。
      再開・CI修正の手配は、委譲元がオーケストレーターならそこへ任せ、直接の依頼では自分で行う。
      再開では、上流を取り直し、記録した候補で未完了の工程から進める。
      上流が進んだ時は、`merge-release`の前なら、新しい上流で`merge-release`からやり直す。
      `merge-release`の後でプッシュの前なら、統合先のHEADが記録した`merged_head`と一致することを確かめ、統合先で`git merge --no-edit <新しい上流の完全OID>`を実行する。
      できた先端を新しい`merged_head`として記録し、上の「push」から続ける（競合したら`git merge --abort`で戻して返す）。
   3. `origin/master`がリリースブランチの先端を含むことを確かめてから、リリースブランチを削除する。
      `git push --force-with-lease=refs/heads/<headのブランチ>:<保持したheadRefOid> origin :refs/heads/<headのブランチ>`を使う。
   4. マージコミットの完全OIDと一致する`master` プッシュのCIの結果を確かめる。
      リリースブランチのCIの再利用（`common-ci-owner`の判定。`docs/development/design-release.md`「必須チェックとCIの実処理所有権」）を含む成功を受理し、対象外でスキップしたジョブを失敗として扱わない。
      `master`で必要なプラグインのバージョンのチェックは別に確かめる。
6. 配布物のリリースを検収する。
   リリースはリリースブランチのCIの成功を受けてマージ前に公開されており（手順2の5）、`master`へのプッシュでは作り直されない。
   `uv run --frozen python scripts/release_dotfiles.py release-assets --head <マージコミットの完全OID>`が終了0なら、マージしたソースに対応する2つのリリースが公開済みである。
   非0なら、出力が示すタグの公開状態と添付を一度確かめる。
   実物の不足を確かめないまま再公開しない（二重公開は配布物を壊す）。
7. マージの後に同じセッションで加えた変更は、変更範囲の検証と`実行レビュー`（`agent-toolkit:exec-review`）を通してからプッシュする。
   取り消しでレビューを省けるのは、変更が入ってから24時間以内で、手編集なしで戻り、原因の証拠がある時だけとする（`.claude/skills/develop-dotfiles/references/verification-publishing.md`「取り消しの手順」）。
   同じ担当がそのプッシュのCIの完了まで待って検収し、runのURLと結果を完了報告に書く。
   process-loopのオーケストレーターが起動した担当では、この変更を通常の公開単位として扱う。
8. 完了を判定する。
   - リリースPRでは、手順5で`origin/master`がマージコミットを指し、リリースブランチを削除し、マージ対象の必須CIと必要なリリースの検収が成功していること。
     ほかのPRでは、宛先のブランチがマージコミットを含み、宛先のプッシュのCIが成功していること。
   - リリースPRでは、手順5の取り込みが `merged_head` を返し、そのOIDを `origin/develop` へ公開し、そのCIの起動と結果を確かめていること。
     続行不能なら公開済みの `master` と `develop` の未完了を分け、止まった工程と再開条件・担当を記録する。
   - 手順3で取得した各指摘の処置が決まっていること（マージ後に届いたレビューは、次の`process-wi`の選定時の監査が回収する）。

   合否はリモートの状態と取り込みの結果で判定し、`git status --short`の出力は現状の情報として添える。
   手順7の変更は、検収済みのマージの結果と分けて報告する。

返す報告には、行った手順に応じて、対象PRと確認したhead OID、マージコミットの完全OID、宛先のブランチとの一致、リリースブランチの削除、統合先への取り込みを含める。
あわせて、`develop` の公開OIDとCIのrun・結果（未完了なら再開条件と担当）、必須CIとReleaseの検収結果、レビューの指摘の処置、`git status --short`を含める。

## 失敗時の対応

- マージした後の工程（ブランチの削除、統合先への取り込みなど）が失敗したら（ローカル同期の見送りと手順5の2の保留を除く）、完了した外部の状態を保ったまま原因を調べ、認可の範囲で直せるものは直して、失敗した工程から続ける。
  リリースPRでも同じにする。
  直せない時と、マージの前の工程（CIとリリースのrunを除く）が失敗した時は、失敗した工程、現在の外部の状態、runのURL、再開に必要な情報を報告して停止する。
  auto-merge、マージ失敗後の自動再試行、自動ロールバックは使わない。
- CIかリリースのrunが失敗したら、run全体の終了状態と失敗ログを確かめ、`agent-basics:bugfix/references/prevention-and-ci.md`「分類」と`agent-toolkit:publish-changes`「CI失敗の証拠と対処」で分類する。
  再実行の要否と通った後の対処は、`agent-basics:bugfix/references/prevention-and-ci.md`「再実行と広域の障害」「試験の成否が揺れた時の扱い」に従う。
  マージ前に、失敗がPRの変更によると分かるか、ほかに修正が要る時は、直して続ける。
  通常のPRなら修正後のheadで手順2から確かめ直し、リリースPRなら`release-dotfiles`の工程4に従って`develop`に修正を取り込み、新しい候補から作り直す。
  記録だけで進める時は、記録を済ませてから検収を続ける。
- CIかリリースのrunの失敗で報告して停止するのは、ログを取得できない、原因が分からない、認可の範囲で直せないなど、先へ進めない時だけにする。
  元のrunの失敗を保ったまま、上と同じ内容を報告する。
- 必須CIの結果の所要時間の判定は`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」に従う。

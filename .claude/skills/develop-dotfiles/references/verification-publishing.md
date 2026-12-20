# 公開前の検証とCI

守る結果: CIが無効化しているローカル専用検査をpush前に確実に通し、CI初回結果の照合で壊れた配布物がホストへ届く事態を防ぐ。

## 公開前の検証

push前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3で比較する。
リリース方式は`develop`へのpushと全体CI、`release-dotfiles`によるCI成功済みPRの`master`へのマージとする。
既存の公開用checkoutは反映後の最初のpushより前に`make install-plugin-version-hook`でバージョン検査を導入する。
`develop`へは次節のpush前チェックを済ませてからpushし、CI全体を並行させる。
レーンか統合で対象と同じtreeに対して済んだ広域の検証は繰り返さない。
この扱いは次節の3つのチェックには適用しない。
リリースの候補は`.claude/skills/release-dotfiles/SKILL.md`「手順」のとおりpush CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

1. `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「前提: statuslineのバージョン」に従う。
2. 本書「push前のチェックとCIだけが実行するチェック」の手順を実行する。

## push前のチェックとCIだけが実行するチェック

push前の検証は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」に従う。
次の手順2・3のチェックはCIのpyfltrが無効にしており、欠陥がCIを通ってホストへ届くため、既定ではpush前に手元で回す（実処理は約2秒と約13秒）。
手順1〜3は、対象と同じtreeで、そのチェック自身が成功した記録を確かめた場合に限り、該当するチェックを省ける。
CI無効項目のすり抜けを防ぐため、候補CIや統合時検証の合格を3つの個別成功記録の代わりにせず、同じtreeでの個別成功記録を確認または実行する。
公開担当の返却の「実行した公開工程」には、手順1〜3のそれぞれについて、実行した結果か、再利用した成功記録の所在を書く。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. `develop`の通常公開で型検査を実行する場合は、公開担当が先に`claude --version`と、`scripts/check_function_hooks_types.py`が選ぶ全ての型の先頭行（`// Written by Claude Code <版>.`）を照合する。
   探索順は`FUNCTION_HOOKS_TYPES`、作業ツリーの生成型、同版の同梱型である。
   読める同版の型があれば再利用し、古い生成型などが優先される場合は今回の検査だけ`FUNCTION_HOOKS_TYPES`に同版の型の絶対パスを指定する。
   なければ同じホストで同版を実行中のClaude Code担当に、組み込みSkillの`plugin-authoring`を一度起動してもらう。
   既存の担当を使えないときだけ、認可と利用枠の範囲内で同版の担当を新たに手配する。
   公開担当が検査直前に版と読み取りを再確認し、準備できなくても検査は省かない。

   `uv run --frozen pyfltr run --commands=function-hooks-types`を単独で先に実行する。
   型が未展開で止まったら（検査コマンドの終了コード2。pyfltrの`command`レコードの`rc`で、pyfltr全体の終了コードは1）、出力が示す操作を取って同じコマンドを再実行する。
   push前の成功記録にするのは、出力に「型のバージョン確認: 使用した全ての型がPATH上のClaude Codeと一致 <版>」の行がある終了0だけとする。
   pyfltrのJSONLの既定出力は成功時に検査の出力を出さない。
   そのため、pyfltrの終了0と、検査コマンドの生出力にその行があることの両方を確かめる。
   生出力は`header`レコードの`run_id`を渡した`uv run --frozen pyfltr show-run <run_id> --commands=function-hooks-types --output`で読む。
   その行がない終了0（別のバージョンか版の分からない型が混じる）は暫定であり、同じバージョンの型で再実行する（できなければ暫定の結果と理由を返す）。
   同じtreeの成功を再利用するときは、その行の版が今の`claude --version`と同じことを確かめ、異なれば再実行する。
3. `uv run --frozen pyfltr run --no-fix --no-always-targets --commands=claude-plugin-validate --short-static=claude-plugin-validate <ファイル...>`で確かめてから公開へ進む。
   ファイルには`git ls-files '*.claude-plugin/plugin.json' '*.claude-plugin/marketplace.json'`が出す全件を渡す（8件以下なら共有枠を待たない）。
   CIがこの検査を無効にするのは、`claude` CLIをCIへ安定して導入できないためである（commit `e65d480537`）。
   CIとローカルの担当の一覧は本書「CIで持つ検証」にある。
   statusline配下に差分のある統合は統合時検証とCIの`statusline-version`で確かめる。
   公開の担当が同じ統合を検証し直す必要はない。
   `plugin-version`はリリースPRのCIと`scripts/release_dotfiles.py prepare`が確かめるため、手元では実行しない。
4. Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない場合は、公開branchへ反映する前に認可済みの候補branchの既存CIでWindows側を確かめる。
   Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従い、Linuxで完全に観測できる変更はローカルの検証と通常のCIで終える。

   pushできないレーン・implementの実装担当は、レビューの前にWindows実機を使うかを作業ごとに決める。
   `pytest.mark.windows`の試験かWindows固有の分岐を変え、環境の規範に接続を認可されたホストがある時は実機を勧める。
   使う場合は、検証するcommitを`git bundle`に入れ、認可を得た接続で`scp`を使ってWindows上の一時領域に渡す。
   bundleから作った一時複製で対象HEADを照合し、`uv sync --frozen`の後、変更した試験だけを実行する。
   検証結果を保存した後に、自分の一時複製とbundleを片付ける。
   使わない場合はWindows未検証を検証結果に明記してレビューへ渡す。
   Windows CIで合否を確定する扱いは変えない。

Windows実機のテストにはテスト側へ`windows` markerを付ける。
CIの領域選択を変えるときは、選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ（Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない）。

## CI試験の初回結果を確認する

`develop`へpushしたCIの待機は、push前に保存したbaselineを使い、`atk run-script wait-ci -- --baseline <baselineの絶対パス> --sha <実際にpushした完全SHA> --timeout 1200`とする。
12分かかった実績（run 49299098729）と順番待ちの余裕を見込んだ待機の上限で、CIの所要の改善判断値とは別の値である。
呼び出し元の実行上限が短い時はバックグラウンドで待機を起動し、終了の通知を待つ。

所要の記録と改善判断には `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」を使う。

CIの対策の効果は、対策を含む最初のOIDと反映日時を起点に記録し、その後のpush（`develop`の新しい20件）とPR（直近30日の全件。3件未満は件数不足）を分けて確かめる。
各runは`gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/1/jobs?per_page=100"`の初回のjobとstepで確かめる。
対象は共通CIを所有し、直下とtoolkitの両方のpytest stepが実行されたrunだけとする（集約jobの結果では確認しない）。
失敗の原因（製品、無関係な試験、原因不明）、jobの時間切れ（上限診断で取消と分ける）、非所有、取消、試験未実行、証拠の欠落を分けて数え、run ID・完全OID・初回のjobとstep・分類根拠を残す。
jobとstepの時刻から準備・試験・保存にかかった時間を記録し、時間切れのrunで未実行のstepを成功に数えない。
不足や原因不明があれば無関係な失敗0件を確認済みとしない（公開は止めない）。

## 公開した変更でCIが失敗したとき

レーンや`merge_branch`を取り込んだ`develop`の公開CIが失敗したら、公開担当はオーケストレーターに対象OIDを知らせ、復旧と無関係な統合を分ける。
初回の失敗ログと差分で原因を調べ、修正を待つ間に他のレーンが失う時間と、変更を取り消して再投入する負担を比べる。

- 他の作業を止めるか修正の見通しが立たず、原因の変更だけを安全に外す方が早いなら、履歴を残す取り消しコミットで復旧する。
  取り消した変更は別のレーンで直し、修正を含む差分が戻ることを検証して再投入する。
- 影響が狭くすぐ直せる場合や、取り消すと後続の正常な変更まで壊す場合は追加修正する。
- 外部障害など変更が原因でない場合は取り消さず、原因の解消後に再検証する。

取り消しも修正と同じレビュー・検証・公開の手順に通し、復旧した先端の公開CI成功を確認して通常の統合を再開する。
Git上の取り消しだけで稼働環境は戻らない。
反映済みの障害では稼働環境の復旧の要否と認可を別に確かめる。

## 公開前フックの仕様

`make setup` はGit pre-pushフック（`scripts/check_plugin_version.py --pre-push`）を導入する。
既存の別のpre-pushフックは上書きしない。
フックは作業ツリーではなくGitが渡す各行の新旧OIDを使い、送信先ごとに次を確かめる。

- `refs/heads/master`（非削除行）: 配布物に差分があるプラグインのバージョンが上がっていることを確かめ、比較基点が無いときは失敗にする。
- `develop`・`master`・`main`・`release/*`・`ci-candidate/*`以外のブランチ（implementの一時ブランチ。修正や統合先のmerge後の再pushを含む）: 送るcommitに対する`--review-static`の成功記録が無いときは送信を止め、実行コマンドを示す。
  有効な記録は、HEADが一致し、基点がそのHEADの祖先で統合先に含まれるものとする。
- `develop`・`master`・`main`・`release/*`・`ci-candidate/*`、ブランチの削除、統合先（`develop`か`origin/develop`）に含まれるcommit、ブランチ以外のrefは`--review-static`の照合対象外とする。

## CIで持つ検証

分けたjobの結果を集約する6件（`test-linux`、`test-windows`、`python-lint (3.15)`、`pytest (3.15)`、`pytest-toolkit (3.15)`、`browser-e2e`）は、`master`向けPRとrelease branchへのpushだけで動く。
他のpushではスキップされるため、合否はrunの結論と、分けた各jobの結果で読む。

CIの`python-lint (3.15)`は、tyを含むlint（`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`）の失敗を集約する。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で8分割した`pytest-toolkit (3.15, 1/8)`〜`(3.15, 8/8)`（必須checkの`pytest-toolkit (3.15)`が集約）が担う。
どれも最低Git 2.34.1で各テストを1回実行する。
作業ブランチへのpushでは前のrunのtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の外にある。

- 必須checkの`test-windows`は、次の3つのjobを集約する。
  `test-windows (tests)`は`windows` markerの試験、`test-windows (codex)`はCodex統合と公開ランチャー、`test-windows (install)`は`install.ps1`の初回導入とバックアップを確かめる。
- `update-dotfiles-upgrade (windows)`: 以前のバージョンからのupdate-dotfilesによる更新。
- `test-linux`: 旧版を適用して候補へ更新する `test-linux (upgrade)` と、新規導入・主要ファイルを確認する `test-linux (install)` の結果を集約する。
  `common-ci-owner` の理由から実処理を行うrunを特定し、両job（集約が動くrunでは集約も）の成功を同じattemptで確認する。
  失敗したjobだけを再実行したattemptの一覧には、前のattemptの成功も元の時刻のまま載る。
  集約が動かないrunでは、`gh api repos/$repo/actions/runs/$run_id/attempts/$attempt`の`run_started_at`と、同じattemptの`/jobs`にある両jobの`started_at`を比べ、どちらのjobも`run_started_at`以降に始まっていれば同じattemptと判定する。
  失敗側のjobログと、そのattemptの `diagnostic-logs-<job>-<attempt>` を確認する（`<job>` はworkflow定義上の識別子）。
  部分再実行でattemptが揃わなければ全jobを実行し直す。
  揺れる欠陥の本番流出を防ぐため、失敗原因を確かめずに再実行の成功だけで公開へ進めてはならず、失敗ログと診断ログから原因を特定する。
- `rust-lint`: `rust/claude-statusline/`のcargoによる検証。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていること。
- `statusline-version`: `develop`とrelease branchへのpushと`master`向けPRで、statuslineのバージョンとタグ。
- `browser-e2e`: 実ブラウザーE2Eの3分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が`rust-lint`（Rustとfixture）と`browser-e2e`（Pythonとserve）を選び、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。

## 統合時の検証の実装と観測

統合時に選ぶ試験と再実行の条件は `.claude/skills/develop-dotfiles/references/verification-integration.md`「統合時の検証の実装と観測」に従う。

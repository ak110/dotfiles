# 公開前の検証とCI

守る結果: CIが無効化しているローカル専用検査をpush前に確実に通し、CI初回結果の照合で壊れた配布物がホストへ届く事態を防ぐ。

## 公開前の検証

push前に手元で回す検証は、`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3で比較する。
`develop`へは次節のpush前チェックを済ませてからpushし、CI全体を並行させる。
レーンか統合で対象と同じtreeに対して済んだ広域の検証は繰り返さない（次節の3つのチェックを除く）。
リリースの候補はpush CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

- 既存の公開用checkoutでは、反映後の最初のpushより前に`make install-plugin-version-hook`でバージョン検査を導入する。
- `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「前提: statuslineのバージョン」に従う。

## push前のチェックとCIだけが実行するチェック

次の3つを実行し、成功の行を確かめてから公開する。
CIのpyfltrがこの検査を無効にしており、欠陥がCIを通ってホストへ届くため、候補のCIや統合時の検証の合格では代えられない。
同じtreeでそのチェック自身が成功した記録があれば省ける。
公開担当の返却の「実行した公開工程」には、それぞれの結果か、再利用した成功記録の所在を書く。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. `uv run --frozen pyfltr run --commands=function-hooks-types`を実行する。
   成功とするのは、終了0で、検査の出力に「型のバージョン確認: 使用した全ての型がPATH上のClaude Codeと一致 <版>」の行がある時だけである。
   成功時は出力が省かれるので、`header`レコードの`run_id`を渡した`uv run --frozen pyfltr show-run <run_id> --commands=function-hooks-types --output`で読む。
   止まった時とこの行がない時は、検査の出力が示す操作で同じ版の型を用意し、再実行する。
   型は同版の`plugin-authoring`を起動した会話が作るので、既存の会話がなければ、認可と利用枠の内で新しく起動する。
   できなければ暫定の結果と理由を返す。
   成功記録を再利用する時は、その行の版が今の`claude --version`と同じことも確かめる。
3. `uv run --frozen pyfltr run --no-fix --no-always-targets --commands=claude-plugin-validate --short-static=claude-plugin-validate <ファイル...>`を実行する。
   ファイルには`git ls-files '*.claude-plugin/plugin.json' '*.claude-plugin/marketplace.json'`が出す全件を渡す。

statuslineの版は、統合時の検証とCI（ジョブは本書「CIで持つ検証」）が確かめる。
`plugin-version`は、リリースPRのCIと`scripts/release_dotfiles.py prepare`が確かめる。
どちらも手元では実行しない。

### Windowsだけで動く変更

Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない時は、公開branchへ反映する前に認可済みの候補branchの既存CIでWindows側を確かめ、合否もそこで確定する。
Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/SKILL.md`「プラットフォーム分岐の検証」に従う。

pushできない実装担当は、レビューの前にWindows実機を使うかを決める（`pytest.mark.windows`の試験かWindows固有の分岐を変え、接続を認可されたホストがある時は実機を勧める）。
使う時は、検証するcommitを`git bundle`で渡し、Windows上の一時領域の複製で対象HEADを照合し、`uv sync --frozen`の後に変更した試験だけを実行し、自分の複製とbundleを片付ける。
使わない時はWindows未検証を検証結果に明記する。

Windows実機のテストにはテスト側へ`windows` markerを付ける。
CIの領域選択を変えるときは、選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ（Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない）。

## CI試験の初回結果を確認する

`develop`へpushしたCIの待機は、push前に保存したbaselineを使い、`atk run-script wait-ci -- --baseline <baselineの絶対パス> --sha <実際にpushした完全SHA> --timeout 1200`とする。
12分かかった実績（run 49299098729）と順番待ちの余裕を見込んだ待機の上限で、CIの所要の改善判断値とは別の値である。
呼び出し元の実行上限が短い時はバックグラウンドで待機を起動し、終了の通知を待つ。

所要の記録と改善判断には `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」を使う。
CIへの対策の効果を確かめる時は、対策を含む最初のOIDと反映日時を起点に、その後のpush（`develop`の新しい20件）とPR（直近30日の全件。3件未満は件数不足）を分けて数える。
各runは集約jobでなく、初回（`attempts/1`）のjobとstepで見て、直下とtoolkitの両方のpytest stepが実行されたrunだけを対象にする。
失敗の原因（製品、無関係な試験、原因不明）、時間切れ、取消、試験未実行、証拠の欠落を分け、不足や原因不明があれば無関係な失敗0件を確認済みとしない（公開は止めない）。

## 公開した変更でCIが失敗したとき

変更と無関係な試験の失敗は、`agent-basics:bugfix/references/prevention-and-ci.md`「試験の成否が揺れた時の扱い」に従う。
同じcommitの再実行で通れば、AWIへ記録して、統合と`develop`への公開を先へ進める。
`master`への公開は、原因の調査が終わっていないことだけでは止めず、`.claude/skills/release-dotfiles/SKILL.md`工程1の既知の退行の確認に当たる時だけ止める。

それ以外の理由で、レーンや`merge_branch`を取り込んだ`develop`の公開CIが失敗したら、公開担当はオーケストレーターに対象OIDを知らせ、復旧と無関係な統合を分ける。
初回の失敗ログと差分で原因を調べ、修正を待つ間に他のレーンが失う時間と、変更を取り消して再投入する負担を比べる。

- 他の作業を止めるか修正の見通しが立たず、原因の変更だけを安全に外す方が早いなら、履歴を残す取り消しコミットで復旧する。
  取り消した変更は別のレーンで直し、修正を含む差分が戻ることを検証して再投入する。
- 影響が狭くすぐ直せる場合や、取り消すと後続の正常な変更まで壊す場合は追加修正する。
- 外部障害など、変更も試験も原因でない場合は取り消さず、障害の解消後に再検証する。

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
  `ci-candidate/*`は、`scripts/ci_candidate.py`がpushの前に同じ条件で照合し、記録がなければ検査を動かす。

## CIで持つ検証

分けたjobの結果を集約する5件（`test-windows`、`python-lint (3.15)`、`pytest (3.15)`、`pytest-toolkit (3.15)`、`browser-e2e`）は、`master`向けPRとrelease branchへのpushだけで動く。
他のpushではスキップされるため、合否はrunの結論と、分けた各jobの結果で読む。

CIの`python-lint (3.15)`は、tyを含むlint（`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`）の失敗を集約する。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で5分割した`pytest-toolkit (3.15, 1/5)`〜`(3.15, 5/5)`（必須checkの`pytest-toolkit (3.15)`が集約）が担う。
どれもコンテナーのGitで各テストを1回実行する。
作業ブランチへのpushでは前のrunのtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の外にある。

- 必須checkの`test-windows`は、次の3種類のjobを集約する。
  `test-windows (tests, 1/2)`と`(tests, 2/2)`は`windows` markerの試験を分けて実行する。
  `test-windows (codex, atk-launcher)`はCodex統合・公開ランチャー・`rust/atk-launcher/`の検証、`test-windows (install)`は`install.ps1`の初回導入とバックアップを確かめる。
- `update-dotfiles-upgrade (windows)`: 以前のバージョンからのupdate-dotfilesによる更新。
- `test-linux`: 旧版を適用して候補へ更新する工程、新規導入・主要ファイルを確認する工程、コンテナーで動かせない試験（`linux_vm` marker）を、1つのjobで順に実行する。
  先の工程が失敗しても後の工程は実行するため、失敗した工程は、ログの`工程結果:`の行の工程名（`upgrade`、`install`、`verify-install`、`vm-tests`）と終了コードで見分ける。
  `common-ci-owner` の理由から実処理を行うrunを特定し、失敗したjobのログと、そのattemptの `diagnostic-logs-<job>-<attempt>` を確認する（`<job>` はworkflow定義上の識別子）。
- `skipped-tests`: 全件を実行するrunで、どのjobでも`skip`だった試験の名前を示して失敗する（`scripts/ci_skipped_tests.py`）。
- `rust-lint`: `rust/claude-statusline/`と`rust/atk-launcher/`（Linux）のcargoによる検証。
  `develop`へのpushでは、statuslineのバージョンとタグも確かめる。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていること。
- `statusline-version`: release branchへのpushと`master`向けPRで、statuslineのバージョンとタグ。
- `browser-e2e`: 実ブラウザーE2Eの3分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が`rust-lint`（Rustとfixture）と`browser-e2e`（Pythonとserve）を選び、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。

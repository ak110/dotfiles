# 統合と公開の検証

統合の検証と公開の担当が、変更範囲だけでは分からない不具合を公開前に見つける。
変更範囲だけを検証する担当は`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」を使う。

## 統合準備での行数検査

マージするレーンの担当は、候補を確定して準備完了を返す前に、候補の作業ツリーで次の検査の成功記録を用意する。
候補HEAD・比較先・引数が一致する成功記録が既にあれば、その`record_path`を準備完了の返却で受理する担当へ渡し、入力が変わった時だけ実行し直す。
`uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>`。
受理する担当は `record_path` の原本で `git_head` が統合入力HEAD、`git_status` が空配列、`wrapper_exit_code` と `child_exit_code` が0であることを確かめる。
比較先は、現在の統合先の完全OIDを入れた `--` の後の引数列を `argv_digest` と照合して確かめる。
上限・例外は統合時と同じとし、合成後の検査を準備の検査で代えない。

## 統合の最終検証

`atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`を、末尾に統合先の完全OIDを付けて実行する。
統合先から候補HEADまでに変わったファイルのlintと、変わったPythonモジュールを直接importする`*_test.py`（変わった試験自身を含む）と常時対象の不変条件の試験（`*_invariant_test.py`）のpytestを、`pyfltr ci`で1回実行する。
選ぶ規則はこれだけとし、取りこぼしの事象ごとに規則を足さない。
漏れは`develop`へのpush後のCI全体が拾う。
所要は試験の数、ホストの負荷、共有実行枠の待ちで変わり、選定は全試験ファイルまで広がりうる。
直接importする試験が107件以下の範囲は約36〜114秒（2026年12月5日）だった。
2026年12月7日、マージ用AWI 27件の候補（pytestへ538ファイル）は、euryaleの負荷平均13〜15で約919秒、20〜34で約1626秒（pytest約1287秒、枠の待ち約280秒）だった。
lintとpytestを分けて起動していた版は、同じ候補で負荷平均10〜13でも約1465秒かかった。
ハングはpyfltrの上限（pytest 1500秒、他900秒）と試験ごとの60秒が打ち切るため、manifestへ`verification_timeout`を渡さない。
渡すと枠の待ちも上限に含まれ、成功する検証を打ち切る。

1. 統合する担当は、統合先の最新内容へ追随した候補をcommitし、`agent-toolkit:process-wi/references/integration.md`に従って`atk lane integrate`を実行する。
   manifestの`verification`にはレーンの変更範囲の検証を渡す。
   統合許可を求める前に、同じmanifestと候補のHEADで`atk lane integrate --check-only`を実行し、出力の`project_verification`にある上の統合時の検証を候補の作業ツリーで実行して、成功を報告へ含める。
   `verification-sync`のように統合時の検証だけが行う検査の失敗を、統合許可の後に直すと再レビューと再許可が要るためである。
2. 統合準備完了の前に、レーンの作業ツリーで`uv run --frozen python scripts/ci_candidate.py --required-only <統合先の完全OID>`を実行する。
   統合先からの変更が、200件以上、`.github/`か`scripts/ci_*.py`、性能検査の基盤、Windowsだけで動く経路のいずれかに当たれば候補のCI全体（約11分）を待ち、失敗したら同じレーンで直してから報告する。
   当たらなければpushせずに終了0で返るので、候補のCIを待たない。
   待つ間に統合先が進んで候補へmergeし直したら、新しいHEADで同じコマンドを再実行する（CIの成功を再利用できるのは同じcommitだけである）。
   条件は統合時の検証が実行しない検査（Windowsの試験、ワークフローの形の試験、性能の基点比較）に当たりやすい変更で、根拠は`docs/development/design-release-verification.md`にある。

## 公開前の検証

`make setup` はバージョン検査のGit pre-pushフックを導入する。
既存の公開用checkoutでは、反映後の最初のpushより先に `make install-plugin-version-hook` で導入する。
フックは作業ツリーではなく、送信先が `refs/heads/master` の非削除行の新旧OIDを検査する。
既存の別のpre-pushフックは上書きしない。
送信先の `master` に比較基点が無いときは検査を失敗にする。

`develop`へは統合後すぐにpushし、CI全体はpushの後に並行させる。
push前に手元で広域の検証を重ねず、pushしたcommitのCIを根拠にする。
リリースの候補は`.claude/skills/release-dotfiles/SKILL.md`「手順」のとおり、push CIが成功した`develop`のcommitから選ぶため、`develop`のCIの失敗はリリースを止めない。

1. `rust/claude-statusline/`に変更があれば、`.claude/skills/release-dotfiles/SKILL.md`「前提: statuslineのバージョン」に従う。
2. 本書「push前のチェックとCIだけが実行するチェック」の手順を実行する。

## push前のチェックとCIだけが実行するチェック

push前の検証は`agent-toolkit:publish-changes/SKILL.md`「検証とCI」に従う。

1. `make sync`で仮想環境を`uv.lock`と`.python-version`へ合わせる。
2. 生成型を前提とする`function-hooks-types`を単独で先に実行する（`uv run --frozen pyfltr run --commands=function-hooks-types`）。
   型が未展開で終了2になったら、`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」のFunction hooksモジュールの項のとおり型を用意する。
   型を`FUNCTION_HOOKS_TYPES`で渡し、同じコマンドを再実行する。
3. CIのpyfltrで無効にしている残りのチェックのうち、CIのジョブが実行しないものを実行する。

   ```bash
   uv run --frozen pyfltr run --commands=claude-plugin-validate
   ```

   `statusline-version`はCIのジョブが、`plugin-version`はリリースPRのCIと`scripts/release_dotfiles.py prepare`が確かめるため、手元では実行しない。
   検証結果を確かめてから公開へ進む。
4. Windowsの分岐の実装、公開ランチャー、テストの入力・配置・共有fixtureを変え、同じ結果を手元で観測できない場合は、認可済みの候補branchの既存CIで、公開branchへ反映する前にWindows側を確かめる。
   Linuxで模した判定値と実Windowsの保証の分け方は`agent-basics:testing-standards/references/testing.md`「プラットフォーム分岐の検証」に従い、Linuxで完全に観測できる変更はローカルの検証と通常のCIで終える。

CIの`python-lint (3.15)`は、tyを含むlintジョブの失敗を集約する。
そのlintは`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`で実行する。
agent_toolkitの起動時の循環importは`agent-toolkit/import_cycle_invariant_test.py`で調べる。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で3分割した`pytest-toolkit (3.15, 1/3)`〜`(3.15, 3/3)`が担う。
必須checkの`pytest-toolkit (3.15)`が全分割の成功を集約する。
これらは最低Git 2.34.1で、skills配下と横断不変条件も含めて各テストを1回実行する。
作業ブランチへのpushでは、両者とも前のrunが残したtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の実行の外にある。

- `test-windows (tests)`: Windows実機でのWindows固有のテスト、Codex統合、公開ランチャーの動作確認。
  Windows固有のテストは`windows` markerで選ばれるため、Windows実機で確かめるテストはCI定義でなくテスト側へmarkerを付ける。
- `test-windows (install)`: Windows実機での`install.ps1`による初回導入、既存設定のバックアップ、主要ファイルの確認。
  必須checkの`test-windows`がこの2つのjobの成功を集約する。
- `update-dotfiles-upgrade (windows)`: Windowsでの以前のバージョンからのupdate-dotfilesによる更新の検証。
- `test-linux`: `install.sh`とchezmoiの実際の適用の確認。
- `rust-lint`: `rust/claude-statusline/`のcargoによる検証。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていることを確かめる。
- `statusline-version`: `develop`とrelease branchへのpushと`master`向けPRで、statuslineのバージョンとタグを確かめる。
- `browser-e2e`: 実ブラウザーE2Eの2分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が選ぶ。
Rustとfixtureの変更は`rust-lint`、Pythonとserveの変更は`browser-e2e`を実行し、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。
選ばずに成功とした結果と判定の失敗・出力の欠落を分け、必須check名と失敗の伝播を保つ。
Pythonのpytest・lint、完全導入と更新の検証には領域の選択を当てない。

## CI試験の初回結果を確認する

対策を含む最初のOIDと反映日時を記録し、GitHub Actionsの`CI`を`develop`へのpushとPRに分けて取得する。
各run IDに`gh api --paginate "repos/$repo/actions/runs/$run_id/attempts/1/jobs?per_page=100"`を使い、`run_attempt`が増えても初回のjobとstepを使う。
対象の実行は、共通CIを所有し、直下とtoolkitの各pytest stepが実際に実行されたrunとする。
集約jobの結果だけでは、試験の実行を確認しない。
`develop`は対策後の対象実行の新しい方から20件、PRは対策後かつ直近30日の対象実行を全件集計する。
PRが3件未満なら件数不足とし、pushと合算しない。

製品の失敗、製品と無関係な試験失敗、原因不明、jobの時間切れ、非所有、取消、試験未実行、証拠の欠落を分けて数える。
jobの時間切れはjobログの上限診断で通常の取消と分け、試験のCPU超過とは数え方を分ける。
jobとstepの時刻から準備・試験・保存にかかった時間を記録し、時間切れ時に未実行のstepを成功に数えない。
run ID、完全OID、初回job・step、失敗の分類根拠を残し、不足や原因不明がある時は無関係な失敗0件を確認済みとしない。
この観測の不足だけでは候補の公開を止めない。

## Windowsの更新を最後まで試す

修正を含む一時複製で `update-dotfiles` を最後まで試す場合は、修正のcommitを認可済みの候補branchへ反映し、そのcommitのCI `update-dotfiles-upgrade (windows)` を使う。
使い捨てのGitHub-hosted Windows runnerで対象checkoutのHEADへ更新し、ジョブが省略されず成功したことを確認する。
特定の起動条件が必要なら、同種の使い捨てrunnerで更新を起動する前にその条件の成立を確認する。
使い捨てrunnerか必要な起動条件を確認できない場合は、起動を見送る。
成否を問わずrunnerの破棄で終え、普段の環境への再適用は後始末に使わない。

普段のWindowsで、一時複製や別HOMEだけを用意して全工程を起動しない。
chezmoiの設定・適用先だけでなく、WinGetなどのユーザー単位の状態も共有し得る。
LinuxでDockerを使った結果は、Windowsの非昇格更新の証拠にしない。

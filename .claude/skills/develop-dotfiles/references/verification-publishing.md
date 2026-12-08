# 統合と公開の検証方式

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

`atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`を、末尾に統合先の完全OIDを付けて実行する。
共有実行枠を1回取り、次の順に`pyfltr ci`を起動し、どれかが失敗したら後を起動しない。

1. lint: 統合先から候補HEADまでに変わったファイルに、下の規則で選んだ試験ファイルを加えて渡す。
2. pytest: 選んだ`*_test.py`（変わった試験自身を含む）と常時対象の`*_invariant_test.py`を、既定の`-m`（`browser`・`perf_controls`・`live_agents`の印の試験を除く）で実行する。
3. 印付きの試験: 選んだ試験のうち印を持つものを、2つの群に分けてそれぞれ起動する（両方に当たるファイルは直接の群だけに入れ、該当が無い群は起動しない）。
   - 試験自身が変わったか、下の参照で変わったPythonファイルを直接使う群: `browser`と`perf_controls`の印の試験。
   - 補助モジュールを経て選んだ群: `perf_controls`の印の試験だけで、`browser`を併記した試験も除く（画面試験は全件がサーバー全体をimportする補助を経るため）。
   - どちらの群も`live_agents`の印の試験は実行せず、印の式は収集と実行の両方に使う。
   - 印付きの試験の収集が失敗（時間切れ・異常終了）したら、該当なしとせず統合時の検証を失敗にする。

使う試験は、試験と、試験がimportする補助モジュール（`_testing/`配下、`*_support.py`、`*_test.py`、`conftest.py`）の1段から選び、本体から本体へはたどらない。
各ファイルの参照は、import、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、ファイル名で起動する同じディレクトリのスクリプトである。
選ぶ規則はimportの構造から決めるこの1つとし、取りこぼしの事象ごとに手書きの規則を足さず、本体を経由する間接の利用などの漏れは`develop`へのpush後のCI全体が拾う。
2026年12月8日、直接importだけの選定はpush後のCIで初めて落ちた5系統（補助経由、文字列のコード片、画面試験の印、ファイル名で起動するスクリプトと`perf_controls`の印）を選ばなかった。
今の規則は失敗を起こした4つの変更で5系統を全て選び（試験ファイル48→103、94→188、50→88、42→68件）、Pythonファイルを変えた直近40件のcommit（マージを除く、`4b5b9febf`まで）で879→1566件だった。
所要の増分はPythonファイルを変えたcommit1件あたり平均約1分と見込み、Pythonファイルを変えないcommitには当てはめない。
この見込みは今の版での部分計測からの推定である（euryale、負荷平均17〜28で94件196秒、画面試験2件96秒、`perf_regression_controls_test.py` 291秒）。
本体を含む推移的な閉包は全1350ファイルの大半（約950件）を選ぶため採らない。
全体の所要の観測は、直接importする試験が107件以下の範囲で約36〜114秒（2026年12月5日）、マージ用AWI 27件の候補（pytestへ538ファイル）でeuryaleの負荷平均13〜15なら約919秒、20〜34なら約1626秒（2026年12月7日）だった。
いずれもlintとpytestを並行させていた版の観測である（lintを先に実行する今の版の所要は未計測）。
既定のpyfltrの検証は自身の上限（pytest 1500秒、他900秒）と試験ごとの60秒がハングを打ち切る。
manifestの`verification_timeout`はレーン固有と既定の検証の両方に掛かるため、実行側に上限の無い検証を含む時だけ両方の所要を覆う値で渡す。
渡した場合も、子孫（pyfltr）が共有実行枠を待つ区間は上限に数えず、実行記録の`slot_waits`へ`kind: descendant`で残る。

## 公開前フックの仕様

`make setup` はバージョン検査のGit pre-pushフックを導入する。
フックは作業ツリーではなく、送信先が `refs/heads/master` の非削除行の新旧OIDを検査する。
既存の別のpre-pushフックは上書きしない。
送信先の `master` に比較基点が無いときは検査を失敗にする。

## CIで持つ検証

CIの`python-lint (3.15)`は、tyを含むlint（`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`）の失敗を集約する。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で3分割した`pytest-toolkit (3.15, 1/3)`〜`(3.15, 3/3)`（必須checkの`pytest-toolkit (3.15)`が集約）が担う。
どれも最低Git 2.34.1で各テストを1回実行する。
作業ブランチへのpushでは前のrunのtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の外にある。

- `test-windows (tests)`（`windows` markerの試験、Codex統合、公開ランチャー）と`test-windows (install)`（`install.ps1`の初回導入とバックアップ）を、必須checkの`test-windows`が集約する。
- `update-dotfiles-upgrade (windows)`: 以前のバージョンからのupdate-dotfilesによる更新。
- `test-linux`: `install.sh`とchezmoiの実際の適用。
- `rust-lint`: `rust/claude-statusline/`のcargoによる検証。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていること。
- `statusline-version`: `develop`とrelease branchへのpushと`master`向けPRで、statuslineのバージョンとタグ。
- `browser-e2e`: 実ブラウザーE2Eの2分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が`rust-lint`（Rustとfixture）と`browser-e2e`（Pythonとserve）を選び、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。

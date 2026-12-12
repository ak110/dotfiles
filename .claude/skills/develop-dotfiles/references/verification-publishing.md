# 統合と公開の検証方式

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

統合時の検証は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`で、末尾に統合先の完全OIDを付けて実行する。
担当は統合準備の報告の前に、`--check-only`の`project_verification`のargvを承認HEADの作業ツリーで実行する。
`atk lane integrate`は`--run-verification`を付けたときだけ、統合のときにも統合先と合成した候補でこれを再実行する。
共有実行枠を1回取り、次の順に`pyfltr ci`を起動し、どれかが失敗したら後を起動しない。

1. lint: 統合先から候補HEADまでに変わったファイルに、下の規則で選んだ試験ファイルを加えて渡す。
2. pytest: 統合先から候補HEADまでに変わった（追加・変更の）`*_test.py`と常時対象だけを、既定の`-m`（`browser`・`perf_controls`・`live_agents`の印の試験を除く）で実行する。
   常時対象は`pyproject.toml`の`pytest-always-targets`で指定する。
   `*_invariant_test.py`のほか、`agent-toolkit/agent_toolkit/`の次の3本を実行する。
   `atk_help_test.py`は全リーフと結果区分の対応、`hook_budget_test.py`はhookの読込予算、`_hooks/output_budget_test.py`は出力上限を確かめる。
   下の規則で選んだだけの変わっていない試験は、常時対象でなければ実行せず（lintには渡す）、`develop`へのpush後のCI全体が実行する。
   `agent-toolkit/agent_toolkit/_atk/serve/static/`配下が変わったときは、模擬DOMで画面のスクリプトを動かすNodeの画面試験（`_run_node_ui`を使う試験）も変わった試験と同じく実行する。
   画面のスクリプトと模擬DOMの食い違いはimportで選べず、push後のCIで初めて見つかったためである（2026年12月8日、develop `e2aed6acd`の25件。15ファイルで約65秒、負荷平均10）。
3. 印付きの試験: 2の変わった試験のうち`browser`か`perf_controls`の印を持つものを、印を含めて実行する。
   `live_agents`の印の試験は実行せず、印の式は収集と実行の両方に使う。
   印付きの試験の収集が失敗（時間切れ・異常終了）したら、該当なしとせず統合時の検証を失敗にする。

2と3の範囲は暫定である（2026年12月8日、WI 20261208-164106-001.md）。
下の規則で選ぶ試験までpytestへ渡すと、5レーン程度の集約でpytestが全体に近い数百ファイルになり（763秒〜約13分）、失敗のたびに全体をやり直して全レーンの統合を止めていた。
取りこぼしはpush後のCIで見つかり、その修正の間も他のレーンの統合は止まらないため、統合を止める時間の短い側を選んだ。
反映後のdevelopへのpushで起きたCIの失敗を、変更前の選定なら統合時に検出できた種類かで分類し、そのCI修正で止まったレーン×時間が、短縮した統合時の検証の時間×統合を待ったレーン数を超えたら、pytestの対象を変わったモジュールを直接importする試験まで戻す。

lintへ加える試験は、試験と、試験がimportする補助モジュール（`_testing/`配下、`*_support.py`、`*_test.py`、`conftest.py`）の1段から選び、本体から本体へはたどらない。
各ファイルの参照は、import、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、ファイル名で起動する同じディレクトリのスクリプトである。
選ぶ規則はimportの構造から決めるこの1つとし、取りこぼしの事象ごとに手書きの規則を足さない。
次の3段落は、この規則でpytestの対象も選んでいた2026年12月8日の暫定化より前の観測である。
2026年12月8日、直接importだけの選定はpush後のCIで初めて落ちた5系統（補助経由、文字列のコード片、画面試験の印、ファイル名で起動するスクリプトと`perf_controls`の印）を選ばなかった。
今の規則は失敗を起こした4つの変更で5系統をすべて選び（試験ファイル48→103、94→188、50→88、42→68件）、Pythonファイルを変えた直近40件のcommit（マージを除く、`4b5b9febf`まで）で879→1566件だった。
所要の増分はPythonファイルを変えたcommit1件あたり平均約1分と見込み、Pythonファイルを変えないcommitには当てはめない。
この見込みは今の版での部分計測からの推定である（euryale、負荷平均17〜28で94件196秒、画面試験2件96秒、`perf_regression_controls_test.py` 291秒）。
本体を含む推移的な閉包は全1350ファイルの大半（約950件）を選ぶため採らない。
全体の所要の観測は、直接importする試験が107件以下の範囲で約36〜114秒（2026年12月5日）、マージ用AWI 27件の候補（pytestへ538ファイル）でeuryaleの負荷平均13〜15なら約919秒、20〜34なら約1626秒（2026年12月7日）だった。
いずれもlintとpytestを並行させていた版の観測である（lintを先に実行する今の版の所要は未計測）。
既定のpyfltrの検証は自身の上限（pytest 1500秒、他900秒）と試験ごとの60秒がハングを打ち切る。
manifestの`verification_timeout`はレーン固有と既定の検証の両方に掛かるため、実行側に上限のない検証を含むときだけ両方の所要を覆う値で渡す。
渡した場合も、子孫（pyfltr）が共有実行枠を待つ区間は上限に数えず、実行記録の`slot_waits`へ`kind: descendant`で残る。

### 失敗後に直した候補の再実行

`atk lane integrate --restart-review --run-verification`で再開した統合は、同じ段（`verification-project-<n>`）の前回の実行が次をすべて満たすときだけ、前回の`record.json`を渡す。
渡す経路は環境変数`AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD`で、渡した記録は結果の`narrowed_from`に残る。

- argv（末尾の統合先の完全OIDを含む）が同じで、非0で終わり、時間切れ・シグナル・記録の保存の失敗がない。
- 前回のHEAD（H1）が今のHEAD（H2）の真の祖先である。
  同じ修正を別の親の上へ合成し直した候補は祖先にならず、初回と同じ範囲で実行する。
- 実行条件（Pythonと環境変数）が、受け渡しの環境変数を除いて同じである。

`scripts/pyfltr_precommit.py`は受けた記録の標準出力（pyfltrのJSONL）とGitの差分から次を確かめる。
すべて満たせばpytestを「前回の失敗ファイル、H1からH2までに変わった`*_test.py`（画面のスクリプトが変わればNodeの画面試験を含む）、常時対象」に絞り、参照した記録、pyfltrのrun_id、ファイル数を出力する。

- lintの実行が成功し、pytestの実行が`completion: completed`で、試験の失敗（`rc: 1`）だけで終わり、失敗したファイルを取り出せる。
- 失敗の件数がaddoptsの`--maxfail`（dotfilesは5）に達していない（達していれば打ち切りで実行されなかった試験がある）。
- H1からH2までに試験の前提ファイル（`pyproject.toml`、`uv.lock`、`conftest.py`、`.python-version`、`agent-toolkit/agent_toolkit/_testing/pytest_plugin.py`）が変わっていない。
- 前回の出力の「統合の検証: 入力の同定値」の行（pyfltrの全体設定の所在と内容、pyfltrとPythonのバージョンのハッシュ）が今と一致する。

1つでも欠ければ理由を出力し、初回と同じ範囲で実行する。
lintと印付きの試験は絞らない（前回はpytestで止まり、印付きの段へ進んでいないため）。
絞った実行が失敗すれば統合先を進めず、次の再開ではその実行を前回として同じ規則を当てる。
同じHEADの成功を再利用しない規則は変えない。
統合時の検証を`atk lane integrate`の前に`verify-command`で自分で実行するときは、前回の失敗した実行の`record_path`を同じ環境変数で渡すと、スクリプトの側の上の条件で同じように絞る。

所要の比較（2026年12月8日、euryale、`-n 2`）の代表入力は、統合先`cbff920195`から226ファイルが変わった合成候補で、H1`5e3349804`が試験1ファイルの失敗、H2`27be03474`がその修正である。
H2で変更前の選定はpytestへ655ファイル（常時対象を除く）を渡す。
初回の規則は変わった試験70と常時対象82の計151ファイルで157秒（負荷平均9〜16）、絞った再実行は前回の失敗とH1から変わった試験7と常時対象の計88ファイルで76秒（負荷平均15〜16）だった。
この2つの所要は、各規則の対象を`git diff`で列挙して`pytest -n 2`へ直接渡した再現の値で、`scripts/pyfltr_precommit.py --integration`の経路（lintとpyfltrを含む）では測っていない。
変更前の全選定は並行レーンの負荷を避けて同じ時点では測らず、同日の統合記録ではH2の全選定が717ファイル554秒（負荷平均19〜20）だった。
H2で実際に落ちた2ファイルはimportで選ばれる変わっていない試験で、新しい規則ではpush後のCIが検出する。
H2から次の修正`755f22305`は合成し直した候補で祖先にならず、全体へ戻る。

## 公開前フックの仕様

`make setup` はバージョン検査のGit pre-pushフックを導入する。
フックは作業ツリーではなく、送信先が `refs/heads/master` の非削除行の新旧OIDを検査する。
既存の別のpre-pushフックは上書きしない。
送信先の `master` に比較基点がないときは検査を失敗にする。

## CIで持つ検証

CIの`python-lint (3.15)`は、tyを含むlint（`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`）の失敗を集約する。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で3分割した`pytest-toolkit (3.15, 1/3)`〜`(3.15, 3/3)`（必須checkの`pytest-toolkit (3.15)`が集約）が担う。
どれも最低Git 2.34.1で各テストを1回実行する。
作業ブランチへのpushでは前のrunのtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の外にある。

- `test-windows (tests)`（`windows` markerの試験、Codex統合、公開ランチャー）と`test-windows (install)`（`install.ps1`の初回導入とバックアップ）を、必須checkの`test-windows`が集約する。
- `update-dotfiles-upgrade (windows)`: 以前のバージョンからのupdate-dotfilesによる更新。
- `test-linux`: 旧版を適用して候補へ更新する `test-linux (upgrade)` と、新規導入・主要ファイルを確認する `test-linux (install)` の結果を集約する。
  `common-ci-owner` の理由から実処理を行うrunを特定し、集約と両jobの成功を同じattemptで確認する。
  失敗側のjobログと、そのattemptの `diagnostic-logs-<job>-<attempt>` を確認する（`<job>` はworkflow定義上の識別子）。
  部分再実行でattemptが揃わなければ全jobを実行し直す。
  失敗の原因を確かめずに再実行の成功だけで公開しない。
- `rust-lint`: `rust/claude-statusline/`のcargoによる検証。
- `plugin-version`: `master`向けPRと`master`へのpushで、配布物が変わったプラグインのバージョンが上がっていること。
- `statusline-version`: `develop`とrelease branchへのpushと`master`向けPRで、statuslineのバージョンとタグ。
- `browser-e2e`: 実ブラウザーE2Eの2分割の結果を集約する必須check（ローカルでは`make test-browser`）。

通常branchのpushは`develop`、PRはbaseとの共通祖先からの変更領域で、`common-ci-owner`が`rust-lint`（Rustとfixture）と`browser-e2e`（Pythonとserve）を選び、文書だけの変更では両方を省く。
共有設定、未知の変更、比較不能、初回push、`master`・`develop`・release branch・`ci-candidate/*`へのpushは両方を実行する。

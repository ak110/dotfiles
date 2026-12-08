# 統合と公開の検証方式

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

`atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`を、末尾に統合先の完全OIDを付けて実行する。
統合先から候補HEADまでに変わったファイルのlintを先に`pyfltr ci`で実行する。
lintが1件でも失敗したらpytestを始めずに失敗で終える。
lintが通った時だけ、変わったPythonモジュールを使う`*_test.py`（変わった試験自身を含む）と常時対象の不変条件の試験（`*_invariant_test.py`）のpytestを、もう1回の`pyfltr ci`で実行する。
使う試験は、試験のimportに加え、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、ファイル名で起動する同じディレクトリのスクリプトから選ぶ。
試験がimportする補助モジュール（`_testing/`配下、`*_support.py`、`*_test.py`、`conftest.py`）の分も1段だけたどり、本体から本体へはたどらない。
既定の`-m`で外れる`browser`と`perf_controls`の試験は、選ばれたら印を含めた3回目の`pyfltr ci`で実行する。
画面試験は全件がサーバー全体をimportする補助を経るため、試験自身が直接importするか変わったファイルだけに限る。
`live_agents`は実backendを使うため実行しない。
スクリプトが共有実行枠を1回取り、その内側で`pyfltr ci`を順に起動するため、pytestの段は枠を待ち直さない。
選ぶ規則はimportの構造から決めるこの1つとし、取りこぼしの事象ごとに手書きの規則を足さない。
本体を経由する間接の利用などの漏れは`develop`へのpush後のCI全体が拾う。
2026年12月8日、直接importだけの選定は、push後のCIで初めて落ちた5系統（補助経由、文字列のコード片、画面試験の印、ファイル名で起動するスクリプトと`perf_controls`の印）を選ばず、公開後の工程をそのたびに30分〜1時間半待たせた。
今の規則は失敗を起こした4つの変更で5系統を全て選び、選ぶ試験ファイルは48→103、94→188、50→88、42→68件だった。
直近40件のcommitでは合計879→1566件で、統合の所要の増分はcommit1件あたり平均約1分（変更が広い統合では数分）と見込む（euryale、負荷平均17〜28で94件196秒、画面試験2件96秒、`perf_regression_controls_test.py`は291秒）。
本体を含む推移的な閉包は全1350ファイルの大半（約950件）を選ぶため採らない。
所要は試験の数、ホストの負荷、共有実行枠の待ちで変わり、選定は全試験ファイルまで広がりうる。
直接importする試験が107件以下の範囲は約36〜114秒（2026年12月5日）だった。
2026年12月7日、マージ用AWI 27件の候補（pytestへ538ファイル）は、euryaleの負荷平均13〜15で約919秒、20〜34で約1626秒（pytest約1287秒、枠の待ち約280秒）だった。
lintとpytestを分けて起動していた版は、同じ候補で負荷平均10〜13でも約1465秒かかった。
これらはlintとpytestを並行させていた版の観測である。
同じ日、textlintが約83秒で失敗した後もpytestが約1414秒続き、1文の修正後に検証を最初からやり直した（約1431秒）。
lintを先に実行する今の版は、成功する統合ではlintの時間（観測で最長約91秒）だけ延び、lintが失敗する統合ではpytestの時間を省く見込みである（変更後の所要は未計測）。
ハングはpyfltrの上限（pytest 1500秒、他900秒）と試験ごとの60秒が打ち切るため、manifestへ`verification_timeout`を渡さない。
渡した場合も、子孫（pyfltr）が共有実行枠を待つ区間は上限に数えず、実行記録の`slot_waits`へ`kind: descendant`で残る。

## 公開前フックの仕様

`make setup` はバージョン検査のGit pre-pushフックを導入する。
フックは作業ツリーではなく、送信先が `refs/heads/master` の非削除行の新旧OIDを検査する。
既存の別のpre-pushフックは上書きしない。
送信先の `master` に比較基点が無いときは検査を失敗にする。

## CIで持つ検証

CIの`python-lint (3.15)`は、tyを含むlintジョブの失敗を集約する。
そのlintは`pyfltr ci --disable=pytest,claude-plugin-validate,statusline-version,plugin-version,function-hooks-types`で実行する。
agent_toolkitの起動時の循環importは`agent-toolkit/import_cycle_invariant_test.py`で調べる。
Python 3.15のpytestは`pytest (3.15)`（直下）と、toolkitを`--test-shard`で3分割した`pytest-toolkit (3.15, 1/3)`〜`(3.15, 3/3)`が担う。
必須checkの`pytest-toolkit (3.15)`が全分割の成功を集約する。
これらは最低Git 2.34.1で、skills配下と横断不変条件も含めて各テストを1回実行する。
作業ブランチへのpushでは、両者とも前のrunが残したtestscopeの記録から影響する試験だけを実行し（`scripts/ci_pytest_impact.sh`）、全件はdevelop・master・release・統合候補へのpushとPRが実行する。
これらと次のジョブはローカルの`make test`の実行の外にある。

- `test-windows (tests)`: Windows実機でのWindows固有のテスト、Codex統合、公開ランチャーの動作確認。
  Windows固有のテストは`windows` markerで選ばれるため、選定はテスト側のmarkerによる。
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
選ばずに成功とした結果と判定の失敗・出力の欠落は異なる状態である。
Pythonのpytest・lint、完全導入と更新の検証は領域の選択の対象外である。

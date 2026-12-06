# 統合と公開の検証方式

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

`atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`を、末尾に統合先の完全OIDを付けて実行する。
統合先から候補HEADまでに変わったファイルのlintと、変わったPythonモジュールを直接importする`*_test.py`（変わった試験自身を含む）のpytestを、横断テストを加えない`pyfltr ci`で1回実行する。
選ぶ規則はこれだけとし、取りこぼしの事象ごとに規則を足さない。
漏れは`develop`へのpush後のCI全体が拾う。
所要は2026年12月5日の実測で、変更17件のcommit（直接importする試験107件）が約36秒、変更60件の範囲（同33件）が約114秒だった。
固定費は`check-script-imports`と`dotfiles-test-copies`の約45秒で、統合の検証の時間上限600秒に収まる。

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

# 統合と公開の検証方式

## 統合準備の起動例

```sh
uv run --frozen python -m agent_toolkit._atk.run_command -- uv run --frozen python scripts/check_file_lines.py --integration-base <統合先の完全OID>
```

## 統合時の検証の実装と観測

`atk lane integrate`は`pyproject.toml`の`[tool.agent-toolkit.lane-integration]`が指す`scripts/pyfltr_precommit.py --integration`を、末尾に統合先の完全OIDを付けて実行する。
共有実行枠を1回取り、統合先から候補HEADまでに変わったファイルのlintを`pyfltr ci`で実行する。
通った時だけ、変わったPythonモジュールを直接importする`*_test.py`（変わった試験自身を含む）と常時対象の`*_invariant_test.py`のpytestを、もう1回の`pyfltr ci`で実行する。
選ぶ規則はこれだけとし、取りこぼしの事象ごとに規則を足さず、漏れは`develop`へのpush後のCI全体が拾う。
観測は、直接importする試験が107件以下の範囲で約36〜114秒（2026年12月5日）、マージ用AWI 27件の候補（pytestへ538ファイル）でeuryaleの負荷平均13〜15なら約919秒、20〜34なら約1626秒（2026年12月7日）だった。
いずれもlintとpytestを並行させていた版の観測である（lintを先に実行する今の版の所要は未計測）。
既定のpyfltrの検証は、pyfltrの上限（pytest 1500秒、他900秒）と試験ごとの60秒がハングを打ち切るため、manifestへ`verification_timeout`を渡さない。
直接pytestを起動するレーン固有の検証（画面試験など）は外側の上限が無いため、`verification_timeout`を渡す。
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

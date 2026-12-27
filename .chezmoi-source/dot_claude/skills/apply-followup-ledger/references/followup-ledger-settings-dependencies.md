# 追従一覧：依存と開発ツール

## 検証前に仮想環境を同期しPythonのバージョンを維持する

- 項目ID: uv-sync-before-verification
- 実施日: 2026年10月
- 内容: 検証前に仮想環境をロックと基準のPythonバージョンへ厳密同期し、後続の検証でもその環境を使う
- 理由: 余分なパッケージや親の`UV_PYTHON`によるバージョンの再選択で、検証結果が変わることを防ぐ
- 当てはまる条件: `uv.lock`と基準のPythonバージョンを持ち、仮想環境を検証へ再利用する
- 適用方法: 推奨ガイドの同期付きMakefile例を使い、検証の前提に厳密同期を置き、後続起動への`UV_PYTHON`の継承を外す
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/recommended.md`「Makefile」と、`github.com/ak110/pytilpack`の`Makefile`
- 適用済みの見分け方: `format`・`test`の前に全groups・extrasと基準のバージョンへ同期し、異なる`UV_PYTHON`を渡しても検証後のPythonのバージョンと依存集合が一致する

## actionlintが使うShellCheckを宣言する

- 項目ID: mise-shellcheck-for-actionlint
- 実施日: 2026年11月
- 内容: ワークフロー内のシェルスクリプトを調べるShellCheckをプロジェクトのmise設定へ加える
- 理由: グローバル設定やCIイメージの同梱ツールへ依存せず、ローカルでもチェックできるようにする
- 当てはまる条件: actionlintを使い、ShellCheckをプロジェクトのツール設定へ宣言していない
- 適用方法: 推奨ガイドのmise設定例に従いShellCheckを宣言し、通常のactionlintからワークフローのシェル部分をチェックする
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/recommended.md`「mise.toml」と`docs/guide/recommended-nonpython.md`「miseで配置を変えるツール設定」
- 適用済みの見分け方: `mise.toml`の`[tools]`に`shellcheck`があり、actionlintから起動できる

## GitHub Actions更新用のpinactを宣言する

- 項目ID: mise-pinact-for-action-updates
- 実施日: 2026年10月
- 内容: 更新処理が使うpinactをプロジェクトのmise設定で解決する
- 理由: ホストの共有設定を変えても、プロジェクトの更新コマンドを実行できるようにする
- 当てはまる条件: Makefileやmiseの更新タスクがpinactを起動する
- 適用方法: `mise.toml`へpinactを宣言し、追跡するmiseロックがあれば更新し、通常のActions更新コマンドで解決を確かめる
- 参照先: `github.com/ak110/pyfltr`と`github.com/ak110/glatasks`の`mise.toml`および`Makefile`
- 適用済みの見分け方: 更新コマンドの呼び出し先pinactがプロジェクトのmise宣言から解決され、個人のグローバル宣言なしで動く

## Corepack同梱に頼らないpnpm運用へ移る

- 項目ID: pnpm-independent-bootstrap
- 実施日: 2026年11月
- 内容: pnpmの初回導入、バージョンの選択、バージョンの更新をCorepack同梱に頼らない手順へそろえる
- 理由: Node.jsのCorepack同梱終了後も、バージョンの固定・integrity検証・公開待機を保つ
- 当てはまる条件: pnpmを使い、導入・CI・更新手順にCorepackを前提とする記述がある
- 適用方法: gv・lcの導入例を基に初回導入とpnpm自身のバージョン管理を分け、setup・hook・CI・監査・更新から同じバージョンを使うように移行する
- 参照先: `github.com/ak110/gv`と`github.com/ak110/lc`の`mise.toml`、`package.json`、`pnpm-lock.yaml`、`pnpm-workspace.yaml`
- 適用済みの見分け方: Corepackなしで導入でき、`packageManager`とロック先頭のバージョンの記録が一致し、`pnpm self-update`が両方を更新し、公開待機が維持される

## 依存の定期脆弱性監査を加える

- 項目ID: scheduled-dependency-audit
- 実施日: 2026年10月〜11月
- 内容: 配布物と開発用依存の監査対象、定期実行、結果の確認先をそろえる
- 理由: 依存を変更しない期間に公表された脆弱性も検出する
- 当てはまる条件: 外部パッケージに依存し、定期監査に含まれない依存がある
- 適用方法: 使用するパッケージ管理系ごとに監査対象を列挙し、定期・手動起動のワークフローと方針を用意し、検出と監査自体の失敗を区別する
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/recommended.md`「依存の脆弱性監査の有効化（任意）」と、`github.com/ak110/gv`・`github.com/ak110/lc`の`.github/workflows/audit.yaml`
- 適用済みの見分け方: scheduleと手動起動があり、実行時・開発用の監査対象と結果の確認先が開発文書に記され、未実行や取得失敗を成功にしない

## miseロックをGitで管理する

- 項目ID: version-control-mise-lock
- 実施日: 2026年10月
- 内容: 開発ツールの解決されたバージョンをmiseロックへ記録し、通常の依存更新へ組み込む
- 理由: `latest`や`lts`を含む環境を再現し、未追跡の生成物による公開停止を防ぐ
- 当てはまる条件: `mise.toml`をバージョン管理し、対応するロックを追跡していない
- 適用方法: miseのロックと参照する副生成物を追跡し、形式を読める最低限必要なmiseのバージョンを宣言し、既存の更新タスクでロックも更新する
- 参照先: `github.com/ak110/gv`と`github.com/ak110/lc`の`mise.toml`、`mise.lock`
- 適用済みの見分け方: Gitがロックと必要な副生成物を追跡し、空の環境で解決でき、ツール変更が通常の更新でロック差分になる

## 文書lintのJavaScript依存を修正する

- 項目ID: javascript-doc-lint-dependency-fixes
- 実施日: 2026年10月
- 内容: 開発用JavaScript依存の脆弱性を、更新・対象を絞った上書き・追跡パッチで解消する
- 理由: 開発用途の依存でも脆弱な実装を保持せず、監査と実際の修正を対応付ける
- 当てはまる条件: 文書lintなどのJavaScript依存をプロジェクトのpnpmで管理する
- 適用方法: 依存の解決元を調べ、修正済みのバージョンへ更新し、通常更新で到達しない場合は互換性を確認して上書きやパッチを適用し、再導入後の実体と文書lintを確かめる
- 参照先: `github.com/ak110/gv`の`pnpm-workspace.yaml`、`pnpm-lock.yaml`（パッチの実例は、パッチを足したコミット`3ecb81cedd`）
- 適用済みの見分け方: 該当勧告の修正が全解決先へ適用され、上書き・パッチに理由と撤去条件があり、脆弱性の放置を防ぐため監査除外だけを修正済みの根拠にしていない

## 遅延インポートの方針をRuffで確かめる

- 項目ID: ruff-lazy-import-policy
- 実施日: 2026年10月
- 内容: Ruff 0.17以降のTID254・TID255を、プロジェクトの遅延インポート方針へ対応付ける
- 理由: 遅延指定の列挙し忘れと即時解決を、方針に応じて検出する
- 当てはまる条件: Pythonコードで遅延インポートや`__lazy_modules__`の使い方を定めている
- 適用方法: TID254と`require-lazy`で列挙方針をチェックし、即時解決も禁止する場合はTID255が抑制されない別設定で調べ、必要な通常インポートだけに理由付きの例外を置く
- 参照先: `github.com/ak110/pytilpack`の`pyproject.toml`と、`docs/development/architecture.md`の依存の向きとインポートを説明する節
- 適用済みの見分け方: 実際に使うRuffのバージョンと設定が方針に合い、列挙の抜けがある入力を拒否し、即時解決を禁じる方針ならその入力も拒否する

## Python 3.15に対応する

- 項目ID: python-three-fifteen-support
- 実施日: 2026年10月
- 内容: 対応バージョン、CI、基準の静的解析環境とローカル環境をPython 3.15へ対応させる
- 理由: 新しいPythonのバージョンの実行時互換性と、基準のバージョンでの検証を確認する
- 当てはまる条件: Pythonプロジェクトで、対応バージョンにPython 3.15が含まれない
- 適用方法: 依存の対応を調べ、対応バージョンの宣言とCI行列へ加え、基準のバージョンを変更する場合は`.python-version`・すべての検証・文書や公開の実行時のバージョンもそろえる
- 参照先: `github.com/ak110/pyfltr`の`pyproject.toml`、`.python-version`、`.github/workflows/ci.yaml`と`docs/guide/recommended.md`「CI」
- 適用済みの見分け方: 対応バージョンの宣言とCIに3.15があり、依存を導入してテストを実行でき、すべての検証を担うバージョンと開発環境が一致する

## 危険なPython構文をRuffで検出する

- 項目ID: ruff-python-security-syntax
- 実施日: 2026年11月
- 内容: 危険なPython構文を検出するRuffの8規則を有効にし、テストコードを除外する
- 理由: 文章の指針に加えてlintで検出し、テストが故障入力として使う構文は維持する
- 当てはまる条件: Pythonコードを持ち、Ruffの規則選択が推奨ガイドの危険構文検出に対応していない
- 適用方法: 推奨ガイドのRuff設定に従い、規則選択と既存のテスト用除外を更新する
- 参照先: `github.com/ak110/pyfltr`の`docs/guide/recommended.md`「pyproject.toml」
- 適用済みの見分け方: ガイドの8規則が選択され、同じ危険構文を含む一時入力をRuffへ渡すと本体名で検出され、テスト名で除外される

## Pythonの長い文字列とコメントの幅だけでコミットを止めない

- 項目ID: ruff-ignore-line-too-long
- 実施日: 2026年12月
- 内容: Ruffの`E501`（1行の幅の超過）をチェックの対象から外し、コードの折り返しは`ruff format`の`line-length`に任せる
- 理由: 整形で折り返せない文字列とコメントだけでコミットが止まり、文を割るか言い換えるだけの直しが繰り返される
- 当てはまる条件: Pythonコードを`ruff format`で整形し、Ruffの規則選択に`E501`が含まれる
- 適用方法: `[tool.ruff.lint]`の`ignore`へ`E501`を足し、`E501`だけのために付けた`noqa`の印を消す
- 参照先: `github.com/ak110/dotfiles`の`pyproject.toml`
- 適用済みの見分け方: 幅を超える文字列だけの行が`ruff check`を通り、幅を超えるコードが`ruff format`で折り返される

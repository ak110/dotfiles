# 姉妹プロジェクトへの同期対象と一覧

## 変更時の同期対象マトリクス

| 変更内容 | dotfiles | pyfltr | pytilpack | smpr | glatasks | gv | lc | ak110/.github |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| GitHub Actions全般 | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| リリースワークフロー | N/A | ★ | ★ | N/A | ★ | ★ | ★ | N/A |
| git-cliff設定 | N/A | ★ | ★ | N/A | ★ | ★ | ★ | N/A |
| Makefile構成 | ★ | ★ | ★ | ★ | ★ | N/A | N/A | N/A |
| commit.template設定 | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| mise設定 | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| pre-commit設定 | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| textlintルール | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| pyfltr設定・更新 | ★ | N/A | ★ | ★ | ★ | ★ | ★ | N/A |
| pinact/アクション更新 | ★ | ★ | ★ | ★ | ★ | ★ | ★ | N/A |
| UV_FROZEN運用 | ★ | ★ | ★ | ★ | N/A | N/A | N/A | N/A |
| ドキュメント構成 | ★ | ★ | ★ | △ | ★ | ★ | ★ | N/A |
| Python CI構成 | ★ | ★ | ★ | ★ | N/A | N/A | N/A | N/A |
| コミュニティ健全性ファイル | ★ | ★ | ★ | △ | ★ | ★ | ★ | ここで編集 |

★=必須同期、△=確認推奨（smprは厳密一致不要）、N/A=スキップ

`commit.template設定`は、setupタスク（`make setup`か`mise run setup`）から`git config --local commit.template .gitmessage`を呼ぶ実装を指し、変える時は`.gitmessage`もそろえる。

## 意図的に維持している差異

次の差異はプロジェクトごとに確定済みの設定と方針である。

- 非同期テストのloopとfixtureの寿命: dotfilesと同梱のagent-toolkitはfunction単位で隔離し、テスト間の未完了のtaskや状態の混入を防ぐ。
  姉妹プロジェクトのsession単位の設定は、各プロジェクトの要件として保つ。
  ブラウザーなどsessionの寿命を明示したfixtureは、宣言した寿命を使う。
- `textlint-rule-prh`（dotfilesのみ）: Claude Codeのコンテキスト汚染を防ぐため、textlint系を特に厳しくする方針である。
- Pythonの対応バージョンとCIで使うバージョンの集合（dotfilesと同梱のagent-toolkit）: ユーザーが過去のPythonのバージョンをサポートしないと決めたため、対応するバージョンを1つ（現在は3.15）に限り、CIも同じバージョンで実行する。
  他のプロジェクトのPythonのバージョンの行列へそろえず、バージョンの宣言は将来のバージョンを許す下限で表す。
- pytilpackの`docs.yaml`に`paths:`なし（pytilpackのみ）: mkdocstringsがPythonのソースから文書を生成するため、ソースの変更でもdocs workflowを起動する。
- Dependabot alertsの有効・無効（dotfiles・GLATasksは有効、pytilpackは無効）: pytilpackはライブラリであり、ロックファイルが開発専用のため、エンドユーザーの実行環境への脆弱性の影響が限られる。
- dotfilesの`AGENTS.md`に「開発手順」「注意点」の章なし（dotfilesのみ）: dotfilesの`AGENTS.md`は概要と参照先の案内だけにし、開発手順と注意点を`.claude/skills/`配下のスキルへ置く。
  そのため、`operate-ak110-projects/references/doc-structure.md`の`AGENTS.md`の必須の章のうちこの2章を適用から外す。

## 一覧の所在と項目

| 区分 | 主題 | 一覧 |
| --- | --- | --- |
| 設定 | Markdownと文書 | `apply-followup-ledger/references/followup-ledger-settings-markdown.md` |
| 設定 | 依存と開発ツール | `apply-followup-ledger/references/followup-ledger-settings-dependencies.md` |
| 設定 | CIとテスト | `apply-followup-ledger/references/followup-ledger-settings-testing.md` |
| 設定 | 品質基準とスキル | `apply-followup-ledger/references/followup-ledger-settings-skills.md` |
| 見直し | 並行処理・常駐・公開・時刻・画面の実行時の振る舞い | `apply-followup-ledger/references/followup-ledger-reviews-runtime.md` |
| 見直し | その他 | `apply-followup-ledger/references/followup-ledger-reviews.md` |

項目の形式は、項目ID、実施日、内容、理由、当てはまる条件、適用方法、参照先、適用済みの見分け方からなる。
現行の設定例はpyfltrの `docs/guide/recommended.md` と `docs/guide/recommended-nonpython.md` にある。

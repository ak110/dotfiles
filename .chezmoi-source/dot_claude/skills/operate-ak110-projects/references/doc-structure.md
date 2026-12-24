# 共通文書の章順と共通ファイルを編集する場所

## README.mdの標準章構成

1. プロジェクト名・1行概要・バッジ
2. 特徴
3. 前提条件（任意）
4. インストール（任意）
5. 設定（任意）
6. 使い方（任意）
7. ドキュメント

## AGENTS.mdの標準章構成

1. プロジェクト概要パラグラフ（必須）
2. 開発手順（必須）
3. アーキテクチャの参照先（任意。docs/development/architecture.mdへの誘導）
4. 実装上の不変条件・コーディング規約（任意。「実装上の不変条件」「コーディング規約」のどちらか一方の章名だけで書いてよい）
5. サブエージェント・スキル連携（任意）
6. 注意点（必須）
7. プロジェクト固有章（任意）

## docs/development/development.mdの標準章構成

1. 開発環境の構築手順
2. 開発コマンド
3. サプライチェーン攻撃対策
4. ドキュメントサイト運用（任意）
5. プロジェクト固有章（任意。glatasksのDocker構成・CI/CD・バックアップとリストア、lcのAnalyzerルールの導入・.NET SDKの更新・環境制限など）
6. リリース手順（リリースサイクルを持つプロジェクトのみ）

## 共通ファイルを編集する場所

`SECURITY.md`、 `CONTRIBUTING.md`、 `.github/ISSUE_TEMPLATE/`、 `.github/PULL_REQUEST_TEMPLATE.md` は、`ak110/.github` のファイルを編集する。
共通のアクセシビリティ方針は `policies/accessibility.md` にあり、既定ファイルではない。
GitHubの既定ファイルはcloneに含まれず、自前のIssueテンプレートが1件でもあるとすべての既定テンプレートが無効になる。

`CLAUDE.local.md` と `CLAUDE.md` アダプターの配送の観測は、dotfilesの `docs/development/audit-records-project-instructions.md` にある。
節は「プロジェクト指示のAGENTS.md対応：2026年9月20日」と「プロジェクト指示のCLAUDE.mdアダプター：2026年9月26日」である。

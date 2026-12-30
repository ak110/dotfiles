# 共通文書の構成と共通ファイルを編集する場所

## README.mdの標準章構成

1. プロジェクト名・1行概要・バッジ
2. 特徴
3. 前提条件（任意）
4. インストール（任意）
5. 設定（任意）
6. 使い方（任意）
7. ドキュメント

## AGENTS.mdに書く内容

章の名前と順はプロジェクトごとに、担当が行う作業に合わせて決め、姉妹プロジェクトの間でそろえない。
どのプロジェクトでも、次の内容が分かるように書く（本文に書くか、ある場所を示す）。

- 何のプロジェクトで、変更する担当が何を保つか
- 作業ごとに、始める前に開く品質基準と資料
- 変更を検証する方法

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
GitHubの既定ファイルはクローンに含まれず、自前のIssueテンプレートが1件でもあるとすべての既定テンプレートが無効になる。

Claude Codeが`AGENTS.md`を読む条件と、`CLAUDE.local.md`がある時の`CLAUDE.md`アダプターの有無による違いを確認した。
観測結果は`docs/development/audit-records-project-instructions.md`「プロジェクト指示のAGENTS.md対応：2026年9月20日」「プロジェクト指示のCLAUDE.mdアダプター：2026年9月26日」にある。

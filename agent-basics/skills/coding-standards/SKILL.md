---
name: coding-standards
user-invocable: false
description: >
  コード・スクリプト・CI設定・Dockerfileを書く・直す・レビューする時、既存ファイルを編集・上書きする時と
  複数ファイルを機械変換する時、文字コード・改行・BOMを扱う時、依存とバージョンの指定を選ぶ・変える時に使う。
  `.gitlab-ci.yml`を編集・確認する時とGitLab CIのキーワード仕様・lintの実行方法を参照する時、
  `import pytilpack`を含むコードを読み書きする時、pytilpackのAPI・CLIを参照する時、
  pytilpackへ依存するプロジェクトでPythonの汎用的な処理を新しく実装する時も使う。
---

# コードの基準

このスキルは、コードを読み手と実行環境の両方にとって正しく保守しやすい形で書くための実装の基準を示す。
既存ファイルを安全に編集する手順、依存とバージョンの扱い、言語・ライブラリ・CIごとの固有の決まりも持つ。

## 書き始める

コードを初めて編集する前に `agent-basics:coding-standards/references/implementation-time.md` の「編集前の読解」「記述順序と命名」「コードの簡潔さ」を読む。
データの扱い、並行処理、エラーの処理、生成物、検査などは、判断する主題の節を読む。
理由や制約をコードに残す時は、同書の「コメントの記述粒度」に従って、名前・型・コード・検査で表せるかを先に比べる。
コードを言い換えるだけのコメントは書かない。
Pythonを初めて編集する時は、例外の有無にかかわらず `agent-basics:coding-standards/references/python.md` の「import・型・docstring」も使う。

既存ファイルを編集・上書きする時（Claude CodeでEditを使う時、Writeで既存ファイルを上書きする前を含む）と、スクリプトで複数ファイルを機械変換する時は、`agent-basics:coding-standards/references/file-editing.md` に従う。
読取状態の前提と、本番のファイルを元のまま保つ変換の順序がそこにあるため。

## 条件付きで読む資料

次の条件が成り立ったら、判断や操作の前にその資料の全文を読む。

- 入力の大きさ・件数・長さ・同時実行数などの処理量の上限を決める・見直す時は、コードを書かない設計・計画・レビューでも `agent-basics:coding-standards/references/implementation-time.md` の「処理量の上限の根拠」を読む。
- 文字コード・改行・BOMを扱う時（入出力、ZIPのファイル名、Unicodeの正規化と比較など）と、識別子やアカウントを大文字小文字を区別せずに比べる処理を実装・レビューする時は、`agent-basics:coding-standards/references/encoding.md` を読む。
  書込ツールが改行やBOMを変える場面と、比較の正規化の決まりがそこにあるため。
- 依存パッケージ、コンテナーイメージ、言語処理系、CI・自動ビルドのツールやactionのバージョン指定を選ぶ・変える作業を起草・計画・実装・レビューする時は、`agent-basics:coding-standards/references/dependency-management.md` を読む。
  配布物が渡す`uvx --from`、`dependencies`、`uv run --with`、PEP 723のバージョン指定、Python対応バージョンの追加、pnpmの導入と更新も含む。
- 自分の配布物のバージョン番号を決める・上げる・レビューする時と、依存先のバージョン番号から互換性を判断する時は、`agent-basics:coding-standards/references/versioning.md` を読む。
- CIから公開までの実行順、必須検証、結果の再利用を設計する時と、`.github/workflows/`のYAMLを編集する時は、`agent-basics:coding-standards/references/github-actions.md` を読む。
- `.gitlab-ci.yml`を編集・確認する時と、GitLab CIのキーワード仕様・典型パターン・lintの実行方法を参照する時は、`agent-basics:coding-standards/references/gitlab-ci.md` を読む。
  私設GitLabで`glab`がTLS証明書の検証エラーを返した時も、同じ資料を読む。
- 機械チェックスクリプトを新設・改修する時は、`agent-basics:coding-standards/references/check-script-design.md` を読む。
  出力の文面はwriting-standardsの「プログラムの出力メッセージ」にも従う。
- `import pytilpack`を含むコードを読み書きする時と、pytilpackのモジュール構成・API・extras・CLIの使い方を参照する時は、`agent-basics:coding-standards/references/pytilpack.md` を読む。
  pytilpackへ依存するプロジェクトでPythonの汎用的な処理を新しく実装する前も、同じ資料を読む。
  自作する前に既存の機能を確かめる手順がそこにあるため。

対象のファイルや依存が次に当たる時は、その言語・ライブラリに固有の決まりを読む。
一般知識で導ける作法は書いておらず、各資料は誤りやすい固有の点だけを持つ。

- Python（`py`。コードとテスト、静的解析の診断への対処と抑制を含む）は `agent-basics:coding-standards/references/python.md` を読む。
- TypeScript（`ts`・`tsx`）は `agent-basics:coding-standards/references/typescript.md` を読む。
  Rust（`rs`）は `agent-basics:coding-standards/references/rust.md`、C#（`cs`）は `agent-basics:coding-standards/references/csharp.md` を読む。
- シェル（`sh`・`bash`・`sh.tmpl`）は `agent-basics:coding-standards/references/bash.md` を読む。
- PowerShell（`ps1`・`ps1.tmpl`・`psm1`・`psd1`、PowerShellからCOMで共有Office文書を編集する時）は `agent-basics:coding-standards/references/powershell.md` を読む。
- Windowsのバッチ（`cmd`・`bat`）は `agent-basics:coding-standards/references/windows-batch.md` を読む。
- `Dockerfile` は `agent-basics:coding-standards/references/dockerfiles.md` を読む。
- `tailwindcss`（v4系）は `agent-basics:coding-standards/references/tailwindcss.md` を読む。
  `alpinejs`（v3系。`<script>`読み込みを含む）は `agent-basics:coding-standards/references/alpinejs.md` を読む。
- `svelte`・`@sveltejs/kit`（Svelte 5・SvelteKit 2〜3）は `agent-basics:coding-standards/references/svelte.md` を読む。
  `react`（関数コンポーネントとHooks）は `agent-basics:coding-standards/references/react.md` を読む。
- `sqlalchemy`（2.0系）は `agent-basics:coding-standards/references/sqlalchemy.md` を読む。
  `drizzle-orm`・`drizzle-kit`（0.x系）は `agent-basics:coding-standards/references/drizzle.md` を読む。

Playwrightの決まりはtesting-standards、設計の判断はdesign-standards、画面の実装はui-ux-standardsが持つ。

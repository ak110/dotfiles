# 運用機能: 生成物の一括同期

## 生成物の一括同期（`sync_generated_files.py`）

生成物の一括同期は`uv run python scripts/sync_generated_files.py`で起動する。

生成物を更新せずに同期の要否だけを確認するモードは持たない。

- 同スクリプトは`sys.executable`で生成器を子プロセス起動するため、
  子が要求するプロジェクト依存（`pytilpack`など）を持つプロジェクト環境のPythonで起動する。
  PEP 723ヘッダーを持たないため、パスを直接渡しても依存なしの隔離環境では起動されない
- 作業ディレクトリを対象の作業用複製（git worktreeなど）へ変更できない場合は、
  `<複製の絶対パス>/.venv/bin/python <複製の絶対パス>/scripts/sync_generated_files.py`の形で起動する。
  移動コマンドと実行コマンドを同一行に並べる形は、作業ディレクトリの解決が曖昧になるため使わない

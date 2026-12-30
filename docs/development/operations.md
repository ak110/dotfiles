# 運用機能の詳細

本リポジトリが配布・設定する運用機能について、人かエージェントが行う手順と、設定値の理由・外部の観測を扱う。

- [Linuxの一時領域](operations-temp.md)
- [tmuxと通知ベル](operations-terminal.md)
- [Claude Codeの質問と出力設定](operations-claude-settings.md)
- [dotfilesの更新と導入モード](operations-update.md)
- [以前のバージョンが残した記録の点検](operations-old-records.md)
- [補完キャッシュとstatusline](operations-shell-statusline.md)
- [Codexの古いバージョン・コンテキスト](operations-codex.md)
- [常駐サービス](operations-services.md)
- [Desktop Commander](operations-desktop-commander.md)
- [agents_serverの委譲先が動かない事象の調査](operations-agents-server.md)
- [process-loopの検証](operations-process-loop.md)
- [週次の費用指標](operations-cost-metrics.md)
- [リリース周期と実施手順](../../.claude/skills/release-dotfiles/SKILL.md)

## 生成物の一括同期（`sync_generated_files.py`）

生成物の一括同期は`uv run python scripts/sync_generated_files.py`で起動する。
生成物を更新せずに同期の要否だけを確認するモードは持たない。

- 同スクリプトは`sys.executable`で生成器を子プロセス起動するため、
  子が要求するプロジェクト依存（`pytilpack`など）を持つプロジェクト環境のPythonで起動する。
  PEP 723ヘッダーを持たないため、パスを直接渡しても依存なしの隔離環境では起動されない
- 作業ディレクトリを対象の作業用複製（git worktreeなど）へ変更できない場合は、
  `<複製の絶対パス>/.venv/bin/python <複製の絶対パス>/scripts/sync_generated_files.py`の形で起動する。
  移動コマンドと実行コマンドを同一行に並べる形は、作業ディレクトリの解決が曖昧になるため使わない

## post-applyの実行と更新時のプロセス停止

`dotfiles-post-apply`は主作業ツリーから実行する。
linked worktreeから実行するとOSアカウント全体の設定が複製を指すため、複製からの実行が必要な場合だけ`dotfiles-post-apply --allow-non-canonical-root`で明示的に解除する。

Windowsで実行ファイル、DLL、仮想環境などを更新する場合、更新処理が所有し、元の稼働状態へ復元できるプロセスだけを停止する。
更新対象の実行ファイル・DLL・仮想環境を、所有しないか復元できないプロセスが保持する場合は、次回への延期、導入済みの実体の保持、補助更新の非致命化から処置を選ぶ。
補助更新の失敗を主目的の更新停止条件にしない。

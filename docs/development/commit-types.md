# コミットメッセージtypeの判定例

本リポジトリには配布物と本リポジトリ専用設定が混在するため、変更対象に応じてtypeを使い分ける。

- 配布物の振る舞いを変える変更は`feat`/`fix`/`perf`相当
  - `.chezmoi-source/`配下: dotfilesユーザーの環境に展開されるため、その振る舞いを変える変更は機能変更
  - `agent-toolkit/`・`agent-basics/`配下: プラグインを使うエージェントの振る舞いが変わる（スキル・役割文書・hook・CLI・`references/`）
  - `pytools/`・`bin/`配下: dotfilesユーザー向けCLIツールのため、挙動変更はそのまま機能変更
- 本リポジトリ専用設定の変更は`chore`相当（リポジトリ直下の`.claude/`・`AGENTS.md`）
- 配布物のエンドユーザー向け説明の変更は`docs`相当（`README.md`・`docs/guide/`配下など）
- 軽微な誤字修正・スタイル調整・コメント整形などは内容にかかわらず`chore`に倒してよい

# 利用者向けガイド

dotfilesとagent-toolkitの導入・設定・日常操作の手順を目的別にまとめる。

## agent-toolkit（Claude Code・Codex共通）

- [agent-toolkitのREADME](../../agent-toolkit/README.md): 概要、前提条件、初回導入、確認と最初の操作
- [agent-basicsのREADME](../../agent-basics/README.md): 品質スキルの単独導入と併用
- [agent-toolkit導入ガイド](claude-code-guide.md): dotfiles環境での導入、モデル別ランチャー、詳細ガイド一覧、更新と移行
- [作業パターン（推奨ワークフロー）](claude-code-workflows.md): 対話型・自律型・一時巡回型・まとめ処理型・定期実行型の選び方
- [WIの登録と回答](claude-code-wi.md): AWI登録、UWI回答、検証OS・ブランチ系統、`process-loop`の運用、GLATasksからの取り込み
- [atk serveの画面と選定設定](claude-code-serve.md): ローカルWeb UIでのWI確認、利用枠、設定、GLATasks連携、Web Push通知、添付
- [設定確認と工程別モデル](claude-code-models.md): 工程別モデル、エンジン順、effort調整、利用枠、費用集計
- [接続の使い分け](claude-code-connections.md) / [接続の設定例](claude-code-connection-examples.md): サブスク・クレジット・従量課金APIの自動切替と認証
- [Claude CodeとVSCodeの設定](claude-code-settings.md): `settings.json`、Code Mode、Mods、`atk config`の設定共有
- [Claude Codeの機能と週次調査](claude-code-features.md): Mods、常時フック、手動スキル、週次Xの承認残額登録
- [環境別導入](claude-code-installation.md): マーケットプレイス、ZIP、Claude Codeクラウド環境、旧規範の回収

## Codex固有の操作

- [Codex利用ガイド](codex-guide.md): モデル別ランチャー、daemon再起動と継続、プラグイン更新、フック信頼、API接続、本体管理

## dotfiles全般・その他

- [dotfilesの導入の補足](dotfiles-installation.md): miseの手動導入
- [dotfilesの任意設定](dotfiles-settings.md): GitHubトークン、Antigravity CLI、OpenCode委譲先、dotfilesプラグイン
- [dirsizeの容量レポート](dotfiles-capacity.md): 開発環境の容量レポートとuvキャッシュ整理
- [SSH設定管理](ssh-config.md): `update-ssh-config`によるSSH設定と公開鍵の生成
- [外部のAIクライアントからPCを操作するMCPサーバー](desktop-commander-mcp.md): 構成、初回の準備、緊急時の停止、別のホストへの移行
- [セキュリティ](security.md): パッケージ公開待機期間と一時的な解除方法
- [AIへの頼み方に役立つ分野別の用語リスト](ai-vocabulary-posts.md): 分野ごとの用語を並べたX投稿の一覧

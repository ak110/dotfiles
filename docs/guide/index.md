# 利用者向けガイド

dotfilesとagent-toolkitの導入・設定・日常操作を、目的から探す。

## agent-toolkit（Claude Code・Codex共通）

### 最初に使う

| 目的 | 次に読む |
| --- | --- |
| 初回導入・最初の操作 | [agent-toolkitのREADME](../../agent-toolkit/README.md)、[端末とランチャー](claude-code-guide.md) |
| クラウドやZIPでの導入 | [環境ごとの導入](claude-code-installation.md) |
| dotfilesの導入でmiseが失敗した | [導入の補足](dotfiles-installation.md) |
| 品質スキルだけを使う | [agent-basicsのREADME](../../agent-basics/README.md) |

### 日常の操作

| 目的 | 次に読む |
| --- | --- |
| どの方法で作業を頼むか選ぶ | [5つの作業パターン（一時巡回型を含む）](claude-code-workflows.md) |
| WIを登録・回答する、process-loopを運用する | [WIの登録と回答](claude-code-wi.md) |
| 画面で回答・通知・状態を確認する | [atk serveの画面](claude-code-serve.md#atk-serveの画面) |
| 他のAIからPCを操作する | [Desktop Commanderの初回準備と停止](desktop-commander-mcp.md) |

### 設定画面から探す

「設定」に出る分類名と同じ順で並べる。

| 分類 | 説明 |
| --- | --- |
| 接続・資格情報 | [接続の使い分け](claude-code-connections.md#接続の使い分け)・[設定例](claude-code-connection-examples.md) |
| 利用枠 | [画面の読み方](claude-code-serve.md#利用枠と従量課金)・[配分とリセット](claude-code-models.md#利用枠とリセット設定) |
| 工程別モデル | [候補の確認と上書き](claude-code-models.md#工程別モデル) |
| 週次・自動実行 | [GLATasksの連携](claude-code-serve.md#glatasksのoauth連携)・[週次調査とX API](claude-code-features.md#週次分析と外部情報の調査) |
| リポジトリ | [処理対象と検証OS](claude-code-wi.md#処理対象と検証os) |
| atk serve | [起動と画面一覧](claude-code-serve.md#起動と画面一覧)・[パスキーでのログイン](claude-code-serve.md#パスキーでログインした人だけに画面を使わせる) |
| 環境 | [設定の適用と確認](claude-code-settings.md#atk-config) |
| 一時指定 | [従量課金の一時指定](claude-code-connections.md#緊急時だけ従量課金を許可する) |

### Claude Codeの個別設定

- [Claude Code・VSCodeの設定](claude-code-settings.md) / [Claude Codeの機能](claude-code-features.md)

## Codex固有の操作

- [Codex利用ガイド](codex-guide.md): 起動、更新・信頼、利用枠、接続

## dotfiles全般・その他

- [dotfilesの任意設定](dotfiles-settings.md): GitHub、回線が遅い時の更新、Antigravity、OpenCode、プラグイン
- [容量の確認](dotfiles-capacity.md) / [SSH設定](ssh-config.md) / [セキュリティ](security.md) / [用語の参考資料](ai-vocabulary-posts.md)

# agent-toolkit導入ガイド（Agent Plugins・Claude Code・Codex）

本書はagent-toolkitの詳細設定・操作とdotfiles固有の運用を扱う。
概要・導入・初回確認は[agent-toolkitのREADME](../../agent-toolkit/README.md)を参照。

## コンセプト

用途、品質基準との責務分担、AWI・UWIの意味は[README](../../agent-toolkit/README.md)を参照。
入口のスキル`atk-mode`と作業ごとのスキル・フック・MCPを併用する構成と、ホストごとの機能範囲は[対応ホストと機能](../../agent-toolkit/README.md#対応ホストと機能)にまとめている。

## 前提条件

agent-toolkitを使うために必要なCLIは[READMEの前提条件](../../agent-toolkit/README.md#前提条件)を参照。
ローカル端末へのagent-toolkitの導入はdotfiles全体（`update-dotfiles`）で行い、単体インストーラーはagent-basicsだけを導入する。
dotfilesユーザーでは、`chezmoi apply`後の処理がAnthropicの公式インストーラーでClaude Codeを導入・更新する。
Codex CLIの導入・更新も同じ処理で行う。
Windowsでは、公式インストーラーで導入したClaude Codeが実行中の場合、その更新を次回へ延期する。
自分で更新し直す場合は、実行中の作業を終えて該当するClaude Codeを終了してから`update-dotfiles`を実行する。
Codexの更新・除去を延期する条件は[Codex利用ガイド](codex-guide.md#codex-cli本体)を参照。
除去を延期した場合は、除去対象の配置から起動したと確認できたプロセスを終了する。
その後、表示された削除コマンドをPowerShellで実行する。
除去を延期した起動ファイルがPATHで先に見つかる間は、表示された更新済みの起動先をフルパスで指定する。
npmやpnpmで導入したClaude Codeとその起動ファイルは自動では削除しない。
公式とは別の起動ファイルがPATHで先に見つかる間は、警告に表示された公式の起動先をフルパスで指定する。
npmやpnpmで導入したClaude Codeが不要と確認できた場合だけ、次の順に手動で削除する。

1. npmやpnpmで導入したClaude Codeが実行中なら終了する。
2. パッケージ内や同名の起動ファイルから、自分で配置・編集したファイルを退避する。
3. 警告に表示された削除コマンドを実行する。

削除コマンドが表示されない警告では、警告が示すnpmや`package.json`を直してから`update-dotfiles`を再実行し、削除コマンドが表示された場合だけ実行する。
本体が見つからない起動ファイルは、不要と確認できたものだけ別の場所へ移す。

## クイックスタート

### ツールキットのインストール

[READMEの導入](../../agent-toolkit/README.md#導入)に従ってdotfilesを導入し、[導入確認](../../agent-toolkit/README.md#導入確認)と[最初の操作](../../agent-toolkit/README.md#最初の操作)へ進む。
dotfilesを導入済みなら`update-dotfiles`か`chezmoi apply`で同じプラグインを設定する。
agent-toolkitだけをdotfilesなしで入れる単体のインストーラーは無い。

### Claude Codeのモデル別ランチャー

`opus`、`sonnet`、`fable`、`poteto-mode`は、それぞれ既定のClaudeモデルを選ぶ。
`--model VALUE`または`--model=VALUE`で指定すると、既定のモデルを渡さない。
`fable`のfallbackと`poteto-mode`のプラグイン設定は変わらない。
`opus --help`などはランチャー自身のヘルプを表示する。
本体のヘルプは`claude --help`で表示する。
モデル別ランチャーは、手動で導入した開発機能を保ちながら、claude.aiの自動連携とChrome連携を止める。
引数の先頭に`--full`を置くと、追加で機能を止めずに起動する。

対話端末で `opus`、`sonnet`、`fable` を使い、`/agent-toolkit:atk-mode` の `add-awi-by-user`、`implement`、`process-user-comments` が終わると、完了報告の表示後にClaude Codeが自動で終了する。
端末に完了報告の本文と再開コマンドが残る。
会話を続けるには、表示されたコマンドを実行する。
無効にするには起動前に環境変数 `AGENT_TOOLKIT_KEEP_SESSION` を設定する（値は任意）。

ユーザーの回答・承認を待つ場合や、未回収の作業や別のセッション内cronが残る場合は終了しない。
自動終了の細かな対象は[完了報告の後の自動終了](../development/operations-claude-settings.md#完了報告の後の自動終了の対象)を参照。

## 詳細設定と操作

- [環境別の導入](claude-code-installation.md)
- [設定確認と工程別モデル設定](claude-code-models.md)
- [接続の使い分け](claude-code-connections.md)
- [接続の設定例](claude-code-connection-examples.md)
- [Claude Codeの推奨設定](claude-code-settings.md)
- [推奨ワークフロー](claude-code-workflows.md)
- [WIの登録と回答](claude-code-wi.md)
- [atk serveの画面と選定設定](claude-code-serve.md)

### 委譲先の名前を付ける

`atk agents list`などで委譲先を見分けられるよう、委譲先には名前が付く。
エージェントへ委譲を頼む時に名前（例: `lane-01-exec`、`設計-review`）を伝えると、起動時に付けられる。
名前の形式はエージェントが`agents_server`の`start`の`label`の説明に従って整える。
既に起動した委譲先の名前は変わらない。

## atkコマンドのPATH設定

インストーラーで導入するユーザーは[READMEの導入](../../agent-toolkit/README.md#導入)を参照。
dotfilesユーザーは`chezmoi apply`で`~/dotfiles/agent-toolkit/scripts`がPATHへ追加される。

## 構成と機能

各機能の説明と操作は[Claude Codeの機能と週次調査](claude-code-features.md)を参照。

### ModsでClaude Codeを拡張する

[ModsでClaude Codeを拡張する](claude-code-features.md#modsでclaude-codeを拡張する)を参照。

### 常時有効な仕組み

[常時有効な仕組み](claude-code-features.md#常時有効な仕組み)を参照。

### 手動で起動する主なスキル

[手動で起動する主なスキル](claude-code-features.md#手動で起動する主なスキル)を参照。

### 週次Xの承認残額を登録する

[週次Xの承認残額を登録する](claude-code-features.md#週次xの承認残額を登録する)を参照。

## 更新と削除

一般の更新・削除は[READMEの更新と削除](../../agent-toolkit/README.md#更新と削除)を参照。
dotfiles管理下のマシンでは`chezmoi apply`でも更新できる。
ここでは既存環境の移行時に必要な補足を扱う。

AWIの登録は`/agent-toolkit:atk-mode add-awi-by-user`で起動する（Codexでは`$atk-mode add-awi-by-user`）。
振り返りとセッション記録の出力も、同じく`review-session`・`export-session`を作業として名指しして起動する。
同名のスキル（`/agent-toolkit:add-awi-by-user`など）として直接起動しても動き、定期実行の`atk run-skill agent-toolkit:review-session --args batch`もそのまま使える。
廃止・移設したスキルの経緯は[配布の構成](../development/architecture-distribution.md#スキルの廃止と移設)を参照。
プラグインとして導入した環境と`update-dotfiles`で更新する環境では、更新時に古いスキルのディレクトリも置き換わる。
スキルのディレクトリを手作業で複製した環境では、古いスキルのディレクトリを削除する。
削除の対象は`wi-standards`と`user-confirmation-and-report`である。
`add-awi-by-user`など再び独立した5つのスキルは、更新した配布物から複製し直す。

接続単位の管理から共有管理サービスへ初めて移行する場合、起動中のClaude Code・Codexの会話は終了まで既存の接続を使う。
会話を強制終了せず、次の通常起動から共有管理サービスを使う（理由は[寿命と初回移行の境界](../development/design-agents-server-service.md#寿命と初回移行の境界)を参照）。
この制約は初回の移行に限られる。
共有管理サービス導入後の更新では、進行中のターンが終了した後、その会話の次の入力を更新したサービスが処理する。
切替のための入力や追加のモデル呼び出しは行わない。

`agents_server`のClaude委譲先は、プラグインと設定ファイルの更新を、進行中のturnが終わった後の次の入力から反映する（仕組みは[プラグイン再読込の設計](../development/design-agents-server-plugin-reload.md)を参照）。
再読み込みに失敗した場合は診断ログを確認し、表示されたプラグインや設定の問題を解消する。
この自動反映は`agents_server`のClaude委譲先が対象で、ユーザーが直接起動したClaude Codeの会話は含まない。

Codexの会話から実行する`update-dotfiles`は更新処理を独立したjobとして実行する。
更新後の結果取得とdaemonの反映条件は[Codex利用ガイド](codex-guide.md#プラグイン更新の反映)を参照。

過去の手順で登録したUser scopeのMCP定義`codex`（`codex mcp-server`）は、インストーラーと`chezmoi apply`が自動で除去する。
自動で除去できなかった場合は、次のコマンドで定義を確認し、旧`codex mcp-server`定義だけを削除する。
独自に追加した定義は内容を確認してから削除する。

```bash
claude mcp get codex
claude mcp remove --scope user codex
```

Codex単独セッションとdotfiles固有の配布内容については[Codex利用ガイド](codex-guide.md)を参照。

## 品質基準だけを導入する

品質スキルの単独導入と適用条件は[agent-basicsのREADME](../../agent-basics/README.md)を参照。

# agent-toolkit導入ガイド（Agent Plugins・Claude Code・Codex）

dotfiles環境でのagent-toolkitの導入・ランチャー利用・詳細ガイドへの案内・更新と移行をまとめる。
概要・前提CLI・初回導入と動作確認は[agent-toolkitのREADME](../../agent-toolkit/README.md)を参照。

## 詳細設定と操作

用途や品質基準との責務分担、対応ホスト別の機能範囲は[README](../../agent-toolkit/README.md#対応ホストと機能)を参照。
日常の操作や個別設定は、目的に応じて次のガイドへ進む。

| 目的 | ガイド |
| --- | --- |
| 日常の作業の進め方（対話・自律・まとめ・定期） | [推奨ワークフロー](claude-code-workflows.md) |
| AWI・UWIの登録・回答と`process-loop`運用 | [WIの登録と回答](claude-code-wi.md) |
| ローカルWeb UIでのWI確認・設定・利用枠 | [atk serveの画面と選定設定](claude-code-serve.md) |
| 工程別モデル・エンジン順・利用枠・費用集計 | [設定確認と工程別モデル](claude-code-models.md) |
| サブスク・クレジット・従量課金APIの切替と認証 | [接続の使い分け](claude-code-connections.md) / [接続の設定例](claude-code-connection-examples.md) |
| Claude Code・VSCodeの推奨設定と`atk config` | [Claude Codeの推奨設定](claude-code-settings.md) |
| Mods・常時フック・手動スキル・週次調査 | [Claude Codeの機能と週次調査](claude-code-features.md) |
| クラウド環境・ZIPなど環境別の導入 | [環境別の導入](claude-code-installation.md) |
| Codex固有の操作（更新・フック・API接続・本体） | [Codex利用ガイド](codex-guide.md) |

## 前提条件と導入

ローカル端末へのagent-toolkit導入はdotfiles全体（`update-dotfiles`または`chezmoi apply`）で行う。
単体インストーラーは品質スキル（`agent-basics`）だけを導入するため、agent-toolkitだけをdotfilesなしで入れるインストーラーはない。

1. [READMEの導入](../../agent-toolkit/README.md#導入)に従ってdotfilesを導入する（`chezmoi apply`後の処理で公式インストーラーによるClaude Code・Codex CLI導入と、`~/dotfiles/agent-toolkit/scripts`のPATH追加も完了する）
2. [導入確認](../../agent-toolkit/README.md#導入確認)と[最初の操作](../../agent-toolkit/README.md#最初の操作)で動作を確かめる

### 更新延期やnpm・pnpm版が残る場合

通常は自動更新で完了するが、次の状態では手動対処が必要になる。

- WindowsでClaude Code実行中: 公式インストーラー版の更新を次回へ延期する。
  すぐ更新したい場合はClaude Codeを終了してから`update-dotfiles`を再実行する（Codexの延期条件は[Codex CLI本体](codex-guide.md#codex-cli本体)）
- 除去を延期した起動ファイルが残る場合: 該当プロセスを終了して表示された削除コマンドをPowerShellで実行する（PATHで先に見つかる間は表示された更新済み起動先をフルパス指定する）
- npm・pnpmで導入したClaude Codeが残る場合: 自動では削除しない（公式より先に見つかる間は警告の公式起動先をフルパス指定する）。
  不要と確認できた場合だけ、次を順に実行する

  1. npm・pnpm版のClaude Codeを終了する
  2. 自分で配置・編集したファイルがあれば退避する
  3. 警告に表示された削除コマンドを実行する

- 削除コマンドが表示されない警告・本体不在ファイル: 警告が示すnpmや`package.json`を直してから`update-dotfiles`を再実行し、削除コマンドが表示された場合だけ実行する。
  本体が見つからない起動ファイルは、不要と確認できたものだけ別の場所へ移す

## 基本的な使い方

### Claude Codeのモデル別ランチャー

`opus`、`sonnet`、`fable`、`poteto-mode`は、それぞれ既定モデルでClaude Codeを起動するランチャーである。

- モデルの上書き: `--model VALUE`または`--model=VALUE`を指定すると既定モデルを渡さない（`fable`のfallbackと`poteto-mode`のプラグイン設定は維持）
- ヘルプ表示: `opus --help`などはランチャーのヘルプ、`claude --help`は本体のヘルプを表示する
- 自動連携の抑制と解除: 手動導入の開発機能を保ったままclaude.ai自動連携とChrome連携を止める。
  先頭に`--full`を置くと停止せずに起動する
- 完了後の自動終了: 対話端末で`opus`・`sonnet`・`fable`から`/agent-toolkit:atk-mode`の`add-awi-by-user`・`implement`・`process-user-comments`を終えると、完了報告と再開コマンドを残して自動終了する。
  回答待ちや未回収作業・セッション内cronが残る場合は終了しない。
  無効にするには起動前に環境変数`AGENT_TOOLKIT_KEEP_SESSION`（値は任意）を設定する（詳細は[完了報告の後の自動終了](../development/operations-claude-settings.md#完了報告の後の自動終了の対象)）

### 委譲先の名前を付ける

`atk agents list`などで委譲先を見分けるため、委譲を依頼するときに名前（例: `lane-01-exec`、`設計-review`）を伝えると起動時に付与される（形式はエージェントが整える。起動後の名前は変わらない）。

## 更新と削除

一般の更新・削除は[READMEの更新と削除](../../agent-toolkit/README.md#更新と削除)を参照（dotfiles環境では`update-dotfiles`か`chezmoi apply`で更新できる）。

- 更新の自動反映: `agents_server`のClaude委譲先は、進行中turn終了後の次の入力からプラグインと設定の更新を自動反映する（ユーザーが直接起動した会話は対象外。失敗時は診断ログを確認。設計は[プラグイン再読込の設計](../development/design-agents-server-plugin-reload.md)）
- Codexからの更新: Codex会話から実行する`update-dotfiles`は独立jobとして動く（結果確認とdaemon再起動は[プラグイン更新の反映](codex-guide.md#プラグイン更新の反映)）

### 更新後に委譲先が残る場合

旧管理サービスは、実行や再開待ち、結果の引き継ぎなどが済むと自動で終了する。
委譲先が一覧に残る場合は、`atk agents show <session-id>`で状態を確認する。
所有元だけが終了しても、委譲先CLIは動いていることがある。
`atk agents kill`は生きている委譲先CLIを停止するため、状態の確認には使わない。
両者の終了を調べるときは、[セッション登録簿](../development/internals-agents-server-state-sessions.md)の`processes`（先頭は所有元、以降は委譲先CLI）のPIDと起動時刻をOSのプロセス一覧と照合する。
一致するプロセスが残る場合や記録が足りない場合は、両者が終了したとは判断しない。

委譲先を起動したルートセッションで`atk agents wait`を実行し、対象の`session_id`の終了結果を受け取る。
通知やほかの担当の結果だけなら、対象の終了結果を受け取るまで待つ。
回収後に`atk agents stop --arguments='{"session_id":"<session-id>"}'`で破棄する。
所有元が生きていれば所有元が登録を解放し、両者が終了していれば別の世代でも所有と書き手の不在を確認して解放できる。

`turn_unobserved`で停止を断られたら、経過時間や`idle`の表示だけで所有元を止めない。
Linuxでは、エラーに示された所有元のPID・起動時刻と実行コマンドを照合し、現行の受付先や自身の接続先でなく、ほかの会話を含めて作業や子プロセスがないと確認できた場合だけ、`kill -TERM <owner_pid>`で旧管理サービスに終了を求める。
終了しなくても強制終了は避ける。

### 旧環境からの移行時の補足

- スキル名と手動複製環境: AWI登録・振り返り・会話出力は[目的を伝えて依頼](claude-code-workflows.md#対話型)できる。
  作業を指定するなら`/agent-toolkit:atk-mode <作業>`（Codexは`$atk-mode <作業>`）または同名の直接スキルで起動する。
  `atk run-skill agent-toolkit:review-session --args batch`も継続利用できる（経緯は[配布の構成](../development/architecture-distribution.md#スキルの廃止と移設)）。
  スキルディレクトリを手作業で複製した環境では、古い`wi-standards`と`user-confirmation-and-report`を削除し、再独立した5スキルを複製し直す
- 共有管理サービスへの初回移行: 接続単位管理からの初回移行時のみ、起動中の会話は終了まで旧接続を使い次の通常起動から共有サービスへ切り替わる（導入後の通常更新では進行中turn終了後の次入力から新サービスが処理。理由は[寿命と初回移行の境界](../development/design-agents-server-service.md#寿命と初回移行の境界)）
- 旧MCP定義`codex`の除去: 過去のUser scope定義`codex`（`codex mcp-server`）は自動除去されるが、残った場合は内容を確認してから次で削除する

```bash
claude mcp get codex
claude mcp remove --scope user codex
```

## 品質基準だけを導入する

品質スキル（`agent-basics`）の単独導入と適用条件は[agent-basicsのREADME](../../agent-basics/README.md)を参照。

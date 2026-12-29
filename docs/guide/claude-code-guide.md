# Claude Code

## ランチャーで起動する

`opus`・`sonnet`・`fable`は、それぞれのモデルでClaude Codeを起動する。
`poteto-mode`は、agent-toolkitとagent-basicsを止め、代わりにpstackを使う。
この間はagent-toolkitのスキルを使えず、APIキーなどを伏せる働きも止まる。

- モデルを替える時は`--model <名前>`を付ける
- 通常起動では、claude.aiの自動連携、Chromeの連携、Playwrightプラグイン（`playwright@claude-plugins-official`）を無効にする。
  これらを使う時は、`opus --full`のように引数の先頭に`--full`を付けると、Claude Codeで有効にした機能を使える
- `opus`・`sonnet`・`fable`では、頼んだことが全部終わると、完了報告を出して自動で終了し、端末に完了報告と再開のコマンドが残る。
  対象は、`/atk-mode`（作業名なしの依頼や質問も含む）・`/add-awi-by-user`・`/implement`・`/process-user-comments`・`/intervene`で始めた会話と、普通の依頼からAWIの登録・実装・AWIのユーザーコメントの反映へ進んだ会話である。
  `/atk-mode process-wi`と`/atk-mode process-loop`は対象外で、終わっても閉じない。
  質問への答えを待つ間や、裏の作業が動いている間は終了しない
- セッションを開いたままにする時は、環境変数`AGENT_TOOLKIT_KEEP_SESSION`に何か値を入れて起動する

起動ごとの接続の選び方は[起動ごとに接続を選ぶ](connections.md#起動ごとに接続を選ぶ)にある。

実行中の処理を止めるキーは`Ctrl+X`に続けて`Ctrl+C`である。
`Esc`の割り当ては、押し間違いで止まるのを防ぐため外してある。
作業が全部終わると、報告の末尾に`以上で、このセッションの作業は全て終わった。`と出る。

## 設定を変える

`~/.claude/settings.json`の`autoCompactWindow`・`feedbackDrafts`と、`/autocompact`で決めた値は、`update-dotfiles`のたびに配布値に戻る。
ずっと変えるには、dotfilesの`share/claude_settings_json_managed.json`を編集する。
キー割り当ては`.chezmoi-source/dot_claude/keybindings.json`を編集する。
どちらも`update-dotfiles`で反映する。

### プラグイン

| 扱い | プラグイン |
| --- | --- |
| 使ってよいもの | `typescript-lsp`（推奨。必要なものは`update-dotfiles`が入れる）、`skill-creator` |
| 無効にしておくもの | `context7`・`claude-md-management`・`pyright-lsp`・`plugin-dev`・`mcp-server-dev`（入れるなら`Disable`にする） |

### VSCodeのターミナル

右クリックの貼り付けを止めるには、VSCodeの`settings.json`に`"terminal.integrated.rightClickBehavior": "nothing"`を足す。

## Code Mode

実験的な機能で、Claude Code 2.1.323以降で使う（[要件](https://code.claude.com/docs/en/code-mode#requirements)）。
初回の起動の確認に答え、`Code Mode (experimental) is on`と出ることを確かめる。

`atk config set claude_code_mode false`で無効にし、`true`で有効に戻す。
次の起動から変わり、全端末で共有する。
別の端末で変えた時、素の`claude`では2回目の起動から変わる。
Remote Control・Chrome連携・computer useを使う時は無効にする。

## Mods

Claude Codeの画面と操作を足すプラグインで、2.1.287以降で使う。
`/plugin`の「Installed」タブで読み込まれているかを確かめ、1つずつ止められる。
作る時は`/plugin-authoring`を使う（[公式の作成ガイド](https://code.claude.com/docs/en/plugins/mods/create)）。
ModはOSの自分の権限で動くため、信頼できるものだけを入れる。

## 組織でModsを使う

組織のOwnerが、claude.aiの「Organization settings」→「Claude Code」→「Managed settings」で設定する（[公式の手順](https://code.claude.com/docs/en/plugins/mods/admin#install-your-organizations-mods-and-set-the-order)）。

1. `extraKnownMarketplaces`でマーケットプレイスを宣言する
2. `enabledPlugins`で`agent-toolkit@ak110-dotfiles`を`true`にする
3. `prependPlugins`に`agent-toolkit@ak110-dotfiles`と`sec-default@builtin`を並べる。
   `sec-default@builtin`は、組み込みの保護を残すために要る

組み込みの保護を使わない組織は、`{"prependPlugins": []}`とすれば全部のModのフックが動く。
反映には時間がかかるため、新しいセッションの`/plugin`で確かめる。

## 困った時

### 更新した後もModやMCPが古い

`/reload-plugins`か`/mcp`を実行する。

### MCPが`CONNECT_TIMEOUT`になる

[導入確認](../../agent-toolkit/README.md#導入確認)の手順で、接続を待つ時間を延ばす。

### 前のバージョンで始まった委譲先が一覧に残る

`atk agents show <session-id>`で状態を見る。
`running`は、ふつうは待てば終わる。
止める時は`atk agents kill <session-id>`を実行する。
「管理サービスが動いていない」と断られたら、もう動いていないので、`atk agents show`の内容を渡して頼み直す。

### Userスコープに古いMCP定義`codex`が残っている

`claude mcp get codex`で確かめ、`claude mcp remove --scope user codex`で消す。

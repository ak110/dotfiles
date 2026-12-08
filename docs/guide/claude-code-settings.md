# Claude CodeとVSCodeの設定

## Claude Codeの推奨設定

以下の設定を推奨する。

agent-toolkitの実効設定は`atk config list`で一覧表示し、`atk config get <KEY>`で値を確認する。
`atk config show`も同じ一覧を表示する。
リポジトリごとの編集可否・処理対象・検証OSは`atk config repos list`で確認する（[登録例](claude-code-workflows.md#自律型)）。

ワークアイテム画面だけで使うリポジトリの短縮名は、`atk config repos set REPO --short-name 名前`で設定する。
`--short-name ''`で解除すると、元のリポジトリ識別子の末尾を表示する。
設定画面の「リポジトリ」からも、同じ値を設定・解除できる。
正規化したリモート識別子の短縮名は、同じprivate-notesを使う端末で共有する。
ローカルにだけ登録したリポジトリの短縮名は、登録した端末にだけ保存する。
短縮名に未対応の端末では従来の識別子の表示と登録操作を続けられる。

### `~/.claude/settings.json`

- `autoMemoryEnabled`: `false`（自動メモリー機能を無効化）
- `feedbackDrafts`: `"off"`（`SendFeedback`ツールを除去し、Claudeによるフィードバック下書きの自動作成を無効化）
- `showClearContextOnPlanAccept`: `false`（plan mode承認時のコンテキストクリアの案内を表示しない）
- `env.CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR`: `"1"`（Bash呼び出しごとに作業ディレクトリをプロジェクトへ戻す）
- `env.CLAUDE_CODE_NO_FLICKER`: `"1"`（画面のちらつきを抑制）
- `env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE`: `"1"`（対応する新規ターミナル会話でCode Modeを有効化。`claude_code_mode`が`false`なら`"0"`）
- `env.PLAYWRIGHT_MCP_OUTPUT_DIR`: ホーム配下の`.cache/playwright-mcp`の絶対パス（Playwright MCPが作業中のリポジトリへ`.playwright-mcp/`を残さないようにする）
- `permissions`: 許可・拒否するツールやパターンを記述
 （[例](https://github.com/ak110/dotfiles/blob/master/share/claude_settings_json_managed.json)）
- `autoCompactWindow`: 作業の区切りでの圧縮ができなかった場合の安全網（配布値は共通定義から生成）

自動圧縮の境界は、モデルごとに`/autocompact <値>`で変えられる（`modelSettings`へ保存され、トップレベルの値より優先される）。
`/autocompact auto`はモデル向けに調整された標準の値へ戻すもので、配布した`autoCompactWindow`へは戻らない。
配布した値へ戻すには、`~/.claude/settings.json`の`modelSettings.<モデル>.autoCompactWindow`を削除する。
トップレベルの`autoCompactWindow`は`update-dotfiles`が設定を更新するたびに配布した値で上書きするため、全モデル共通の値を手で変えても次の更新で戻る。
値を変えて残すには`/autocompact`を使う（[設定の仕様](https://code.claude.com/docs/en/settings-reference#modelsettings)）。

`feedbackDrafts`はトップレベルの配布値であり、`/config`で変えても次の`update-dotfiles`で`"off"`へ戻る。
恒久的に変える場合は配布原本`share/claude_settings_json_managed.json`を編集し、`update-dotfiles`で反映する。

### Code Mode

Code ModeはClaude Code 2.1.323以降のネイティブ実行ファイルと、対応アカウント・モデルを必要とする。
初回起動では確認に回答し、画面の`Code Mode (experimental) is on`を確認する。
Agent SDK、`-p`、VSCodeパネルは対象外である。
Remote Control、Chrome連携、computer useは併用できず、Code Modeの会話をDesktopやcloudへ移動できない。
会話の再開にもCode Modeを有効にしたターミナルを使う。
詳細な対応条件は[公式のCode Mode手順](https://code.claude.com/docs/en/code-mode#requirements)を参照。

Code Modeを使うかは共有設定`claude_code_mode`（`atk config set claude_code_mode false`など）で切り替える。
変えた値は次の起動から反映される。

- `opus`・`sonnet`・`fable`などのラッパーは、起動のたびに設定の値を渡すため、どのホストで変えても次の起動から反映される。
  Code Modeで始めた会話は、`claude_code_mode`が`true`の間にラッパーの`--resume`で再開する。
- 素の`claude`は`~/.claude/settings.json`の`env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE`に従う。
  同じホストで変えた場合は、変えた時点でこの値も書き換わり、次の起動から反映される。
  別のホストで変えた場合は、このホストで最初にClaude Codeを起動した時に書き換わるため、その次の起動から反映される。

### `/plugin`コマンド

claude-plugins-officialのプラグインは次の方針で扱う。

- 推奨: `typescript-lsp`（必要な`typescript-language-server`と`typescript`は`update-dotfiles`の`full`モードで導入する）
- 無効: `context7`（インストール済みなら自動で無効化）
- 任意: `skill-creator`
- 参照のみ（有効化しない）: `plugin-dev`・`mcp-server-dev`（エージェントが品質基準の案内に従って資料として読むため導入は不要。有効化するとスキルが自動で起動し、質問が増える）
- 無効: `pyright-lsp`（Claude Codeがインストールを推奨するが、インストール後に`Disable`）
- 無効: `claude-md-management`（インストール済みなら自動で無効化）

各プラグインを無効にする理由は[Claude Codeの設定の配布](../development/operations-claude-settings.md#配布する設定と除去する旧設定)を参照。

### Modsの確認と停止

CLIは`claude --version`で2.1.287以降か確認する。
`/plugin`のInstalledタブで読み込まれたModを確認し、個別に無効化できる。
agent-toolkitのModを読み込んだ会話では、更新後に `apply_runtime_changes` で再読み込みを予約できる。
反映の結果は同じ会話に届く。
Modを読み込んでいない場合は `/reload-plugins` を使う。
`agents_server` や `pyfltr` への接続が失敗したときはModがあればClaudeが自分で再接続を予約できる。
Modがなければ `/mcp` を使う。
Modを有効にしたメインの会話で単独のバックグラウンド処理として`atk agents wait`を実行していた場合は、手動の`/restart`や`/update`の後も同じ会話で待機を続ける。
再開の条件は[背景完了と自動再開の設計](../development/design-agents-server-background-resume.md#再起動をまたぐ待機)にある。
ほかのバックグラウンド処理やCode ModeのREPL内実行は停止せず、実行中はClaude Code本体が再起動を拒否することがある。
`disableAllHooks: true`はユーザーのModsに加えて設定hookとstatuslineも止めるため、個別停止を優先する。
組織の制御や読み込まれない場合は[公式の読み込み条件](https://code.claude.com/docs/en/plugins/mods/overview#turn-mods-on-or-off)を参照。

agent-toolkitのModを読み込んだメインのターミナル会話で`/atk`を実行すると、担当を選び、指示を追送し、effortを相対変更できるパネルを開く。
パネルには既存の集計を使った、会話と子孫の推定費用も表示する。
effortはモデルの推論量を調整する設定であり、変更は対象担当の次のターンから適用される。
パネルを閉じるには「閉じる」またはEscを使う。

### 組織でModsを利用する設定

組織の管理者は、組み込みガードを保持したまま必要なModを組織のModとして配布できる。
組織のOwnerがclaude.aiで「Organization settings」「Claude Code」「Managed settings」の順に開いて設定する。
Claude Code 2.1.324以降でリモートmarketplaceを使う場合は、管理設定で次の3点を指定する。

- `extraKnownMarketplaces`でmarketplaceを宣言する
- `enabledPlugins`で対象プラグインを`true`にする
- `prependPlugins`または`appendPlugins`へ対象プラグインのIDを列挙する

agent-toolkitのIDは`agent-toolkit@ak110-dotfiles`である。
ローカルmarketplaceを組織配布する場合は、管理設定の絶対パスと各端末の配置を合わせ、marketplaceからプラグインを相対パスで列挙する。
そのディレクトリと上位ディレクトリは管理者だけが書き込めるようにする。

`prependPlugins`を指定する場合は、組み込みガードを保持するため`sec-default@builtin`も列挙する。
`strictKnownMarketplaces`はインストールできるmarketplaceを制限する設定であり、Modを組織のModとして区分する設定ではない。
digestを使う設定例はClaude Code 2.1.322で確認した。
設定する際は導入済みのClaude Codeのバージョンに対応する[公式の組織Mod配布手順](https://code.claude.com/docs/en/plugins/mods/admin#install-your-organizations-mods-and-set-the-order)を参照する。

組み込みガードを使わない組織では、管理設定へ`{"prependPlugins": []}`を指定する方法もある。
この指定は組み込みガード全体を外し、すべてのModのhookが省略されずに動く。
特定のhookだけを有効にする設定ではないため、ガードを保持したい組織では前述の組織Modの配布を使う。
server-managed settingsで配信する場合は、サーバーがその会話の設定を確認するまでガードが残ることがある。
設定を保存した直後に反映されない場合は、時間をおいて新しい会話で確認する。
適用後は`/plugin`で対象Modの制限通知を確認する。
必要なら新しい会話を`claude --debug`で起動し、対象Modが`tier prepend`で読み込まれたかを確認する。
管理設定の実配信は組織ごとに異なり、ここでは個別組織での適用成功を確認していない。

### VSCode設定（任意）

ターミナル内での右クリックによる意図しない貼り付けを防ぐ場合は、`settings.json`へ以下を追加。

```json
{
  "terminal.integrated.rightClickBehavior": "nothing"
}
```

## atk config

`atk serve`の「設定」は`execute_model`などCLIと同じキー名を項目名にし、日本語の説明を小さい補足として表示する。
キーボードで項目や入力欄へ移動した時も説明を読み上げる。
値の出所と反映の時機を確認し、保存値を変更する。
画面を開けない環境では、`atk config show`で実効値を確認し、`atk config --help`で利用できる操作を調べる。

既定値と同じ値を保存すると、値を固定せずに既定値に従う（後で既定値が変わると新しい既定値で動く）。
既定値と異なる値を保存すると、その値に固定する。
画面は各端末の行に「既定値に従う」か「固定」を示し、固定した設定は項目名の横にも「固定」と出す。
固定した値を外すには、画面の「既定値に戻す」を押すか、`atk config set <キー> --clear`を実行する。
アカウントごとの設定と、表を持つ`repositories`・`account_settings`は対象外である。

設定ディレクトリは、Linuxでは`$XDG_CONFIG_HOME/agent-toolkit`、未指定なら`~/.config/agent-toolkit`である。
Windowsでは`%LOCALAPPDATA%\agent-toolkit`を使い、`%APPDATA%`（Roaming）は使わない。
実際のパスは`atk config get config_dir`で確認する。

### 設定の共有

同じprivate-notesを同期する端末では、`atk config set`で変更できる設定を、待受や同時実行数など端末ごとの設定を除いてprivate-notesの`atk-config.json`で共有する（端末ごとに保存するキーは[設定の保存先](../development/design-serve-shell.md#設定の保存先)を参照）。

Claudeの接続先は`claude_credits_env`と`claude_payg_env`、Xの接続先は`weekly_research_x_env`を端末に保存する。
`codex_payg_provider`と、両者の従量課金上限（`claude_payg_weekly_budget_usd`、`codex_payg_weekly_budget_usd`）も端末に保存する。
ブラウザーから週予算を変更するときは、`atk serve`の「利用枠」→「従量課金」で、ClaudeかCodexの欄にある「週予算を変更」を押す。
変更する端末の行に米ドルで金額を入力し、「保存」を押す。
通常の予算を保存しても、「設定」→「一時指定」の値が有効な間は一時指定が優先される。
アカウントや契約が異なっても、端末の資格情報と課金設定は共有先へ複製しない。
リポジトリでは編集可否、検証OS、系統、GitHubの取り込み設定を共有する。
cloneの場所と巡回の有無は端末ごとに保存する。
端末ごとの保存先のパスは共有しない。
Claudeの認証情報とXのBearerトークンは[端末ごとの接続設定](claude-code-connections.md#認証の用意)へ保存する。

private-notesにGitの同期先（remote）が無い時も、共有する設定はprivate-notesの`atk-config.json`へ保存してcommitし、同期先ができてから同期する。
private-notes自体の無い端末では、全ての設定を端末に保存する。
環境変数と一時指定は従来どおり保存値より優先する。

同期先へ届かない間にcommitした共有設定は、届いた後の同期で同期先の内容の上へ載せ直す。
その間に別の端末が変えたキーは残し、この端末が変えたキーだけを反映する。
同じキーを両方の端末が別の値へ変えていた場合は、先に同期先へ届いた値を使う。
使わなかったキーは名前だけを警告に表示し、値は表示しない。
この端末の値を使う場合は`atk config set`で設定し直す。

別の端末で登録済みのリポジトリは、その端末のcloneを1コマンドで関連付ける。

```bash
atk config repos set github.com/example/project --path ~/project
```

cloneのoriginが登録と違う場合は関連付けない。
新しく関連付けた端末で巡回するには `--process-loop` を指定する。
既存の端末の巡回有無はこの関連付けで変わらない。
pathの無い登録は`atk config repos list`に「この端末には未登録」と表示され、その端末では巡回しない。
originが無くパスでしか識別できない登録は、端末側だけに残る。
この登録と、private-notesの無い端末の登録は、`atk config repos list`と設定画面に「この端末だけ」と保存先の理由を表示する。

端末の`config.json`に残る共通の値（共有の仕組みより前に登録したリポジトリの共通属性と、共有する設定キーの値）は、atkの次の実行（`atk config`・`atk wi`・`atk serve`）で自動的に共有設定へ移る。
ユーザーの操作は要らない。
共有に同じ登録かキーがあり値が違う場合は、他の端末が既に使っている共有の値を残す。
この端末で使わなかった値は、実行時の警告と設定画面の該当する登録に表示する。
共有設定で削除済みの登録について端末に残る記録は消す。
共有設定へ書けない間は移行を次の実行へ持ち越し、その間も共有の値を優先して端末の値と合わせて動く。

### 未知の設定キーと重複保存の扱い

廃止されたキーや未知のキーが`config.json`か`atk-config.json`に残っていても、読み込み時に無視する。
共有設定キーがローカルの`config.json`にもある場合は、共有設定の値を使い、ローカルの値は[設定の共有](#設定の共有)の自動移行で共有設定へ移すか消す。
